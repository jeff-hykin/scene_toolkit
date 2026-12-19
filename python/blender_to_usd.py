"""Run inside Blender: import a mesh/scene file and export it as USD with materials.

    blender -b --factory-startup --python blender_to_usd.py -- <input> <output> [options]

The blender-to-usd wrapper does this for you.

A Blender built without USD (nixpkgs' macOS build) cannot export USD, so then
this exports .glb to $SCENE_TOOLKIT_FALLBACK_GLB and the wrapper finishes the
job with mesh-to-usd.
"""

import argparse
import os
import sys

import bpy


IMPORTERS = {
    ".obj": lambda path: bpy.ops.wm.obj_import(filepath=path),
    ".fbx": lambda path: bpy.ops.import_scene.fbx(filepath=path),
    ".glb": lambda path: bpy.ops.import_scene.gltf(filepath=path),
    ".gltf": lambda path: bpy.ops.import_scene.gltf(filepath=path),
    ".ply": lambda path: bpy.ops.wm.ply_import(filepath=path),
    ".stl": lambda path: bpy.ops.wm.stl_import(filepath=path),
    ".dae": lambda path: bpy.ops.wm.collada_import(filepath=path),
    ".usd": lambda path: bpy.ops.wm.usd_import(filepath=path),
    ".usda": lambda path: bpy.ops.wm.usd_import(filepath=path),
    ".usdc": lambda path: bpy.ops.wm.usd_import(filepath=path),
    ".usdz": lambda path: bpy.ops.wm.usd_import(filepath=path),
    ".blend": None,
}


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    parser = argparse.ArgumentParser(
        prog="blender-to-usd",
        description="Import .obj/.fbx/.glb/.gltf/.ply/.stl/.dae/.blend with headless Blender and export .usd/.usda/.usdc/.usdz with materials.",
    )
    parser.add_argument("input")
    parser.add_argument("output", help=".usd, .usda, .usdc or .usdz")
    parser.add_argument("--no-materials", action="store_true", help="do not export materials")
    parser.add_argument("--no-textures", action="store_true", help="do not copy textures next to the output")
    parser.add_argument("--selected-only", action="store_true", help="only export the selected objects")
    parser.add_argument("--apply-modifiers", action="store_true", help="bake modifiers into the exported meshes")
    parser.add_argument("--root", default="", help="root prim path for everything exported (e.g. /Root)")
    args = parser.parse_args(argv)

    extension = os.path.splitext(args.input)[1].lower()
    if extension not in IMPORTERS:
        parser.error(f"cannot import {extension} files; supported: {', '.join(IMPORTERS)}")
    input_path = os.path.abspath(args.input)
    output_path = os.path.abspath(args.output)
    if extension == ".blend":
        bpy.ops.wm.open_mainfile(filepath=input_path)
    else:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        IMPORTERS[extension](input_path)

    if not bpy.app.build_options.usd:
        fallback = os.environ.get("SCENE_TOOLKIT_FALLBACK_GLB")
        if not fallback:
            print("blender-to-usd: this Blender was built without USD", file=sys.stderr)
            sys.exit(1)
        print("blender-to-usd: this Blender has no USD exporter; exporting glb for mesh-to-usd", file=sys.stderr)
        result = bpy.ops.export_scene.gltf(
            filepath=fallback,
            export_format="GLB",
            use_selection=args.selected_only,
            export_apply=args.apply_modifiers,
            export_materials="NONE" if args.no_materials else "EXPORT",
        )
        if "FINISHED" not in result:
            print(f"blender-to-usd: glb export failed ({result})", file=sys.stderr)
            sys.exit(1)
        return

    export_args = {
        "filepath": output_path,
        "selected_objects_only": args.selected_only,
        "export_materials": not args.no_materials,
        "export_textures": not args.no_textures,
        "apply_modifiers": args.apply_modifiers,
    }
    if args.root:
        export_args["root_prim_path"] = args.root
    # Option names move between Blender versions; drop the ones this one lacks.
    known = {prop.identifier for prop in bpy.ops.wm.usd_export.get_rna_type().properties}
    export_args = {key: value for key, value in export_args.items() if key in known}
    result = bpy.ops.wm.usd_export(**export_args)
    if "FINISHED" not in result:
        print(f"blender-to-usd: export failed ({result})", file=sys.stderr)
        sys.exit(1)
    print(f"blender-to-usd: wrote {args.output}")


main()
