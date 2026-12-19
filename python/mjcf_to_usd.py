"""mjcf-to-usd: export an MJCF (MuJoCo XML) scene to USD with mujoco.usd.

This is MuJoCo's own exporter: it writes what MuJoCo would render (meshes,
primitives, materials, textures, lights, cameras) at the model's initial pose
(or a keyframe), not physics schemas. It is for getting a scene into a USD
viewer or renderer, not a physics-ready Isaac asset.
"""

import argparse
import os
import shutil
import sys
import tempfile


def fix_exporter_output(layer):
    """Two things mujoco.usd gets wrong that usdchecker flags: no metersPerUnit
    (MJCF is in meters) and UsdPrimvarReader varname authored as a token."""
    from pxr import Sdf, Usd, UsdGeom

    stage = Usd.Stage.Open(layer)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    for prim in stage.Traverse():
        attribute = prim.GetAttribute("inputs:varname")
        if attribute and attribute.GetTypeName() == Sdf.ValueTypeNames.Token:
            value = attribute.Get()
            prim.RemoveProperty("inputs:varname")
            prim.CreateAttribute("inputs:varname", Sdf.ValueTypeNames.String).Set(str(value))


def main():
    parser = argparse.ArgumentParser(
        prog="mjcf-to-usd",
        description="Export an MJCF scene (what MuJoCo renders: geoms, materials, textures, lights, cameras) to USD.",
    )
    parser.add_argument("input", help="MJCF .xml file")
    parser.add_argument("output", help="output .usd, .usda or .usdc")
    parser.add_argument("--keyframe", help="pose the scene at this keyframe (name or index) instead of qpos0")
    parser.add_argument("--steps", type=int, default=0, help="simulate this many steps first (e.g. to let objects settle)")
    parser.add_argument("--frames", type=int, default=1, help="record this many frames (time samples), one per --steps-per-frame")
    parser.add_argument("--steps-per-frame", type=int, default=1, help="physics steps between recorded frames")
    parser.add_argument("--camera", action="append", default=[], help="also export this MJCF camera (repeatable)")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    import mujoco
    import mujoco.usd.exporter as exporter_module

    extension = os.path.splitext(args.output)[1].lower().lstrip(".")
    if extension not in ("usd", "usda", "usdc"):
        parser.error("output must end in .usd, .usda or .usdc")

    model = mujoco.MjModel.from_xml_path(args.input)
    data = mujoco.MjData(model)
    if args.keyframe is not None:
        key = int(args.keyframe) if args.keyframe.isdigit() else mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_KEY, args.keyframe)
        if key < 0 or key >= model.nkey:
            parser.error(f"no keyframe {args.keyframe}")
        mujoco.mj_resetDataKeyframe(model, data, key)
    mujoco.mj_forward(model, data)
    for _ in range(args.steps):
        mujoco.mj_step(model, data)

    work = tempfile.mkdtemp(prefix="mjcf_to_usd_")
    try:
        exporter = exporter_module.USDExporter(
            model=model,
            output_directory="pkg",
            output_directory_root=work,
            camera_names=args.camera or None,
            verbose=not args.quiet,
        )
        for frame in range(args.frames):
            if frame > 0:
                for _ in range(args.steps_per_frame):
                    mujoco.mj_step(model, data)
            exporter.update_scene(data=data)
        exporter.save_scene(filetype=extension)
        package = os.path.join(work, "pkg")
        written = os.path.join(package, "frames", f"frame_{exporter.frame_count}.{extension}")

        # The exporter writes the layer in frames/ and its textures/meshes in
        # assets/ referenced as ../assets/...; keep that layout next to the output.
        out_path = os.path.abspath(args.output)
        out_dir = os.path.dirname(out_path)
        stem = os.path.splitext(os.path.basename(out_path))[0]
        assets_dir = os.path.join(out_dir, f"{stem}_assets")
        from pxr import Sdf, UsdUtils

        layer = Sdf.Layer.FindOrOpen(written)
        if os.path.isdir(os.path.join(package, "assets")) and os.listdir(os.path.join(package, "assets")):
            if os.path.exists(assets_dir):
                shutil.rmtree(assets_dir)
            shutil.copytree(os.path.join(package, "assets"), assets_dir)
            prefix = "../assets/"

            def remap(asset_path):
                if asset_path.startswith(prefix):
                    return f"./{stem}_assets/{asset_path[len(prefix):]}"
                return asset_path

            UsdUtils.ModifyAssetPaths(layer, remap)
        fix_exporter_output(layer)
        layer.Export(out_path)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"mjcf-to-usd: wrote {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
