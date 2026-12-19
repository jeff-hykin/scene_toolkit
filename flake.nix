{
    description = "CLI tools for turning 3D assets into simulator-ready USD";

    inputs = {
        nixpkgs.url = "github:NixOS/nixpkgs/d233902339c02a9c334e7e593de68855ad26c4cb";
    };

    outputs = { self, nixpkgs }:
        let
            systems = [ "aarch64-darwin" "x86_64-linux" "aarch64-linux" ];
            forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
            gltfTransformVersion = "4.5.1";
            # the python env is keyed by uv.lock, so changing a dependency makes a fresh one
            lockId = builtins.substring 0 12 (builtins.hashFile "sha256" ./uv.lock);

            toolsFor = pkgs:
                let
                    lib = pkgs.lib;
                    python = pkgs.python312;
                    src = lib.cleanSourceWith {
                        src = ./.;
                        filter = path: type:
                            let base = baseNameOf path; in
                            base == "pyproject.toml" || base == "uv.lock" || base == "python"
                            || lib.hasInfix "/python/" path;
                    };
                    # Linux wheels (usd-core, mujoco, coacd) expect these on the loader path.
                    linuxLibs = lib.optionalString pkgs.stdenv.isLinux ''
                        export LD_LIBRARY_PATH="${lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib pkgs.zlib pkgs.libGL pkgs.xorg.libX11 pkgs.xorg.libXext pkgs.xorg.libXrender pkgs.xorg.libXt ]}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
                    '';
                    # Runs a file inside the pinned python env (made by uv from uv.lock on first use).
                    pythonEnv = pkgs.writeShellScriptBin "scene-toolkit-python" ''
                        set -eu
                        cache="''${SCENE_TOOLKIT_CACHE:-''${XDG_CACHE_HOME:-$HOME/.cache}/scene_toolkit}"
                        env_dir="$cache/venv-${lockId}"
                        if [ ! -f "$env_dir/.ready" ]; then
                            echo "scene_toolkit: creating the python environment in $env_dir (first run only)" >&2
                            mkdir -p "$cache"
                            UV_PROJECT_ENVIRONMENT="$env_dir" UV_PYTHON="${python}/bin/python3.12" UV_PYTHON_DOWNLOADS=never \
                                ${pkgs.uv}/bin/uv sync --frozen --no-install-project --quiet --project "${src}" >&2
                            touch "$env_dir/.ready"
                        fi
                        ${linuxLibs}
                        if [ "''${1:-}" = "--venv-bin" ]; then
                            name="$2"
                            shift 2
                            exec "$env_dir/bin/python" "$env_dir/bin/$name" "$@"
                        fi
                        exec "$env_dir/bin/python" "$@"
                    '';
                    pyTool = name: script: pkgs.writeShellScriptBin name ''
                        export SCENE_TOOLKIT_ASSIMP="''${SCENE_TOOLKIT_ASSIMP:-${pkgs.assimp}/bin/assimp}"
                        exec ${pythonEnv}/bin/scene-toolkit-python "${src}/python/${script}" "$@"
                    '';
                    # the mesh-to-usd tests (tests/), against this flake's mesh-to-usd
                    tests = pkgs.writeShellScriptBin "scene-toolkit-test" ''
                        export MESH_TO_USD="${pyTool "mesh-to-usd" "mesh_to_usd.py"}/bin/mesh-to-usd"
                        export RENDER_PREVIEW="${pyTool "render-preview" "render_preview.py"}/bin/render-preview"
                        export CONTACT_SHEET="${pyTool "contact-sheet" "contact_sheet.py"}/bin/contact-sheet"
                        exec ${pythonEnv}/bin/scene-toolkit-python "${./tests}/test_mesh_to_usd.py" "$@"
                    '';
                    usdTool = name: pkgs.writeShellScriptBin name ''
                        exec ${pythonEnv}/bin/scene-toolkit-python "${src}/python/usd_tools.py" ${name} "$@"
                    '';
                    coacd = pkgs.writeShellScriptBin "coacd" ''
                        exec ${pythonEnv}/bin/scene-toolkit-python --venv-bin coacd "$@"
                    '';
                    gltfTransform = pkgs.writeShellScriptBin "gltf-transform" ''
                        export DENO_NO_UPDATE_CHECK=1
                        exec ${pkgs.deno}/bin/deno run --allow-all --quiet "npm:@gltf-transform/cli@${gltfTransformVersion}" "$@"
                    '';
                    blenderToUsd = pkgs.writeShellScriptBin "blender-to-usd" ''
                        for arg in "$@"; do
                            if [ "$arg" = "-h" ] || [ "$arg" = "--help" ]; then
                                exec ${python}/bin/python3 - "$@" <<'EOF'
                        import sys, types
                        sys.modules["bpy"] = types.ModuleType("bpy")
                        sys.argv = ["blender-to-usd", "--"] + sys.argv[1:]
                        exec(open("${src}/python/blender_to_usd.py").read())
                        EOF
                            fi
                        done
                        set -eu
                        # $BLENDER picks another Blender (e.g. the official app, which has USD built in)
                        blender="''${BLENDER:-${pkgs.blender}/bin/blender}"
                        work="$(mktemp -d)"
                        trap 'rm -rf "$work"' EXIT
                        export SCENE_TOOLKIT_FALLBACK_GLB="$work/scene.glb"
                        "$blender" -b --factory-startup --python-exit-code 1 \
                            --python "${src}/python/blender_to_usd.py" -- "$@"
                        if [ -f "$SCENE_TOOLKIT_FALLBACK_GLB" ]; then
                            positional=()
                            skip_next=0
                            for arg in "$@"; do
                                if [ "$skip_next" = 1 ]; then skip_next=0; continue; fi
                                case "$arg" in --root) skip_next=1 ;; -*) ;; *) positional+=("$arg") ;; esac
                            done
                            ${pyTool "mesh-to-usd" "mesh_to_usd.py"}/bin/mesh-to-usd "$SCENE_TOOLKIT_FALLBACK_GLB" "''${positional[1]}"
                        fi
                    '';
                    toolNames = [ "mesh-to-usd" "render-preview" "contact-sheet" "mjcf-to-usd" "usdcat" "usdtree" "usdchecker" "usdzip" "coacd" "gltf-transform" "assimp" ];
                    index = pkgs.writeShellScriptBin "scene-toolkit" ''
                        cat <<'EOF'
                        scene_toolkit: 3D assets -> simulator-ready USD

                          mesh-to-usd     .glb/.gltf/.obj/.fbx/.ply/.stl/.usd -> +Z up, meters .usda/.usdc/.usdz (--up/--unit/--front, colors, textures, --collision-hulls)
                          render-preview  model -> .png/.jpg in headless Blender (checker floor, +X arrow, --views, --variant, --primvar)
                          contact-sheet   grid of images with captions (name, tris, license from render-preview's .json)
                          mjcf-to-usd     MuJoCo MJCF scene -> USD (mujoco.usd exporter)
                          blender-to-usd  .obj/.fbx/.glb/.dae/.blend -> USD via headless Blender (the .#blender / .#full outputs)
                          usdcat          print / convert / flatten USD layers
                          usdtree         print a stage's prim tree
                          usdchecker      validate a stage (USD validation framework)
                          usdzip          make or list a .usdz
                          coacd           convex decomposition of a mesh (CoACD)
                          gltf-transform  inspect / optimize .glb/.gltf (@gltf-transform/cli)
                          assimp          convert between ~40 mesh formats (assimp export in.fbx out.glb)

                        Each takes --help (assimp: assimp help).
                        EOF
                    '';
                in rec {
                    mesh-to-usd = pyTool "mesh-to-usd" "mesh_to_usd.py";
                    mjcf-to-usd = pyTool "mjcf-to-usd" "mjcf_to_usd.py";
                    render-preview = pyTool "render-preview" "render_preview.py";
                    contact-sheet = pyTool "contact-sheet" "contact_sheet.py";
                    usdcat = usdTool "usdcat";
                    usdtree = usdTool "usdtree";
                    usdchecker = usdTool "usdchecker";
                    usdzip = usdTool "usdzip";
                    inherit coacd;
                    gltf-transform = gltfTransform;
                    assimp = pkgs.assimp;
                    blender-to-usd = blenderToUsd;
                    scene-toolkit = index;
                    default = pkgs.symlinkJoin {
                        name = "scene_toolkit";
                        paths = [ index mesh-to-usd render-preview contact-sheet mjcf-to-usd usdcat usdtree usdchecker usdzip coacd gltf-transform pkgs.assimp ];
                    };
                    blender = pkgs.symlinkJoin { name = "scene_toolkit-blender"; paths = [ blenderToUsd pkgs.blender ]; };
                    full = pkgs.symlinkJoin { name = "scene_toolkit-full"; paths = [ default blender ]; };
                    python-env = pythonEnv;
                    test = tests;
                };
        in {
            packages = forAll toolsFor;
            apps = forAll (pkgs:
                let tools = toolsFor pkgs; in
                nixpkgs.lib.genAttrs
                    [ "mesh-to-usd" "render-preview" "contact-sheet" "mjcf-to-usd" "usdcat" "usdtree" "usdchecker" "usdzip" "coacd" "gltf-transform" "blender-to-usd" "scene-toolkit" ]
                    (name: { type = "app"; program = "${tools.${name}}/bin/${name}"; })
                // { assimp = { type = "app"; program = "${pkgs.assimp}/bin/assimp"; }; }
                // { test = { type = "app"; program = "${tools.test}/bin/scene-toolkit-test"; }; }
            );
            devShells = forAll (pkgs: {
                default = pkgs.mkShell { packages = [ (toolsFor pkgs).default ]; };
                full = pkgs.mkShell { packages = [ (toolsFor pkgs).full ]; };
            });
        };
}
