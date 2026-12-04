{
  description = "Auto Worklog - Automatic work time tracking with screen lock detection";

  inputs = {
    # nixos-26.11 until it has togglcli, then back to nixos-unstable (see the togglcli-workaround check)
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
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
              echo "nixpkgs has togglcli now: (1) in nix/deps.nix delete 'togglcli' and 'togglcliWorkaroundNeeded' and use ps.togglcli, (2) delete this check, (3) point the nixpkgs input in flake.nix back to github:NixOS/nixpkgs/nixos-unstable and run nix flake update nixpkgs" >&2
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
