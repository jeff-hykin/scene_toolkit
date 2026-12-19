# scene_toolkit

CLI tools for turning 3D assets into simulator-ready USD, from one nix flake.

```sh
nix shell github:jeff-hykin/scene_toolkit            # everything but Blender
nix shell github:jeff-hykin/scene_toolkit#full       # plus blender-to-usd (Blender is ~1 GB)
nix run github:jeff-hykin/scene_toolkit#mesh-to-usd -- chair.glb chair.usda
```

With [dtk](https://github.com/jeff-hykin/dtk): `dtk scene_toolkit <command> ...` (built on first use).

## Tools

| command | what it does |
| --- | --- |
| `mesh-to-usd in out` | .obj/.glb/.gltf/.ply/.stl/.off -> .usda/.usdc/.usd/.usdz. Keeps the node tree, vertex colors, base colors and base color textures (UsdPreviewSurface). `--collision-hulls` adds CoACD convex hulls with `UsdPhysics.CollisionAPI` (drawn as guides), `--collision-mesh` collides with the render mesh, `--rigid-body [--mass kg]` makes it dynamic, `--z-up` turns a Y-up glTF Z-up. |
| `mjcf-to-usd in.xml out.usda` | MuJoCo's own USD exporter (`mujoco.usd`): what MuJoCo renders (geoms, materials, textures, lights, cameras) at qpos0, a `--keyframe`, or after `--steps`; `--frames N` records an animation. No physics schemas. |
| `blender-to-usd in out` | headless Blender: .obj/.fbx/.glb/.gltf/.ply/.stl/.dae/.blend -> USD with materials and textures. In the `blender` / `full` packages only. `BLENDER=/path/to/blender` uses another Blender. |
| `usdcat` | print a layer, or convert/flatten it (`-o out.usdc`, `--flatten`) |
| `usdtree` | print a stage's prim tree (`-a` attributes, `-s` names only) |
| `usdchecker` | validate a stage with USD's validation framework (`--strict`, `--dumpRules`) |
| `usdzip` | make a .usdz (`usdzip out.usdz --asset in.usda`) or list one (`-l`) |
| `coacd -i in.obj -o hulls.obj` | CoACD convex decomposition |
| `gltf-transform` | inspect / optimize / compress .glb (`@gltf-transform/cli`, run by deno) |
| `assimp` | convert between ~40 formats (`assimp export in.fbx out.glb`, `assimp info`) |
| `scene-toolkit` | list these |

Every command takes `--help` (`assimp help`).

## How it is built

- Python tools run in a uv environment made from `uv.lock` on first use, kept in
  `~/.cache/scene_toolkit/venv-<lock hash>` (`$SCENE_TOOLKIT_CACHE` moves it). It uses PyPI wheels
  (usd-core 26.11, mujoco, coacd, trimesh) because nixpkgs' openusd is not in the binary cache for
  macOS and builds for a long time. The first run needs network.
- Pixar's `usdcat`/`usdtree`/`usdchecker`/`usdzip` are C++ binaries since USD 25 and the usd-core
  wheel does not ship them, so these are small python versions with the common flags
  (`python/usd_tools.py`).
- assimp and Blender come from nixpkgs; gltf-transform is fetched from npm by deno on first use.
- nixpkgs builds Blender without USD on macOS. There `blender-to-usd` has Blender export a .glb
  (materials and textures included) and hands it to `mesh-to-usd --z-up`. To use Blender's own USD
  exporter on a Mac, point `BLENDER` at the official app:
  `BLENDER=/Applications/Blender.app/Contents/MacOS/Blender blender-to-usd in.fbx out.usda`.
  On linux the nixpkgs Blender has USD and its exporter is used directly.
- `mjcf-to-usd` fixes two things mujoco's exporter gets wrong that `usdchecker` flags: no
  `metersPerUnit`, and a primvar reader `varname` written as a token instead of a string.

## Tested

On aarch64-darwin (macOS 26), 2026-12-18. A cube, a textured cylinder, a two-object glb scene,
a concave L-shape and a small MJCF scene (plane with a checker texture, box, sphere, stl mesh):

- `mesh-to-usd`: glb, obj (textured), ply (vertex colors), stl -> usda/usdc/usd/usdz; all pass `usdchecker`. `--collision-hulls` on the L-shape gives 2 hulls.
- `mjcf-to-usd`: single frame and a 30-frame animation; pass `usdchecker`.
- `usdcat`, `usdtree`, `usdchecker`, `usdzip` (make and list): work.
- `coacd`: works.
- `gltf-transform inspect` / `optimize`: work.
- `assimp export` glb -> obj and glb -> fbx: work; the obj then goes through `mesh-to-usd`.
- `blender-to-usd`: glb and fbx -> USD with nixpkgs' Blender 5.1.1 (through the glb route) and with
  the official Blender 5.1.0 app via `BLENDER` (native USD exporter); all pass `usdchecker`.

x86_64-linux and aarch64-linux evaluate but have not been run. On linux the wrappers put
libstdc++, zlib, libGL and the X11 libraries on `LD_LIBRARY_PATH` for the wheels.
