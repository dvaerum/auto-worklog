{
  description = "Auto Worklog - Automatic work time tracking with screen lock detection";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      self,
      nixpkgs,
      flake-utils,
      ...
    }:
    flake-utils.lib.eachSystem [ "x86_64-linux" "aarch64-linux" ] (
      system:
      let
        pkgs = import nixpkgs { inherit system; };
        python = pkgs.python313;

        auto-worklog = import ./nix/package.nix {
          inherit pkgs;
          python3Packages = python.pkgs;
        };

      in
      {
        packages = {
          default = auto-worklog;
          auto-worklog = auto-worklog;
        };

        devShells.default = import ./nix/devshell.nix {
          inherit pkgs;
          python3 = python;
        };

        apps.default = {
          type = "app";
          program = "${auto-worklog}/bin/auto-worklog";
          meta.description = auto-worklog.meta.description;
        };

        # Fails (as a reminder, it never blocks a build) once nixpkgs has togglcli itself.
        checks.togglcli-workaround =
          if (import ./nix/deps.nix).togglcliWorkaroundNeeded python.pkgs then
            pkgs.runCommand "togglcli-workaround" { } "touch $out"
          else
            pkgs.runCommand "togglcli-workaround" { } ''
              echo "nixpkgs has togglcli now: delete 'togglcli' and 'togglcliWorkaroundNeeded' from nix/deps.nix, use ps.togglcli, and delete this check" >&2
              exit 1
            '';

        formatter = pkgs.nixpkgs-fmt;
      }
    )
    // {
      homeModules.default = import ./homeManagerModules/default.nix;
      homeModules.auto-worklog = import ./homeManagerModules/default.nix;
    };
}
