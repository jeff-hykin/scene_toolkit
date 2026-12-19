"""render-preview: render a model headless in Blender: a neutral checker floor, a fixed camera framing its box, a soft
key light and a small red arrow on the floor at its +X end (the front, in a +Z up model).

The model is read as USD (other formats go through mesh-to-usd first, so they are +Z up, meters). pxr composes the
stage the way any USD consumer does: --variant picks a variant (lod=low), --primvar sets a constant primvar on the
default prim (body_color=0.8,0.1,0.1), and each mesh's UsdPreviewSurface is evaluated, following its inputs to
UsdUVTexture files and to UsdPrimvarReader_* (the primvar found on the mesh or inherited from an ancestor, else the
reader's fallback). So a recolor shows only if the USD's own shading network carries it; nothing is painted in Blender.
Blender only lights and renders the evaluated meshes.

Writes the image (several --views side by side) and <out>.json beside it: name, triangles, size, views, and source /
license / author from a meta.json beside the model (what contact-sheet captions with).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

import numpy as np
import trimesh
from PIL import Image
from pxr import Sdf, Usd, UsdGeom, UsdShade

HERE = os.path.dirname(os.path.abspath(__file__))
USD_EXTENSIONS = (".usd", ".usda", ".usdc", ".usdz")
VIEWS = ("3q", "side", "top", "front")


def find_blender():
    for candidate in (os.environ.get("BLENDER"), "/Applications/Blender.app/Contents/MacOS/Blender", shutil.which("blender")):
        if candidate and os.path.exists(candidate):
            return candidate
    raise RuntimeError("no Blender: set BLENDER=/path/to/blender (or use the scene_toolkit blender package)")


def parse_value(text):
    values = [float(v) for v in text.split(",")]
    return values[0] if len(values) == 1 else tuple(values)


def open_stage(path, variants, primvars):
    stage = Usd.Stage.Open(path)
    if not stage:
        raise RuntimeError(f"could not open {path}")
    root = stage.GetDefaultPrim() or next(iter(stage.GetPseudoRoot().GetChildren()), None)
    if root is None:
        raise RuntimeError(f"{path} has no prims")
    stage.SetEditTarget(stage.GetSessionLayer())
    for name, value in variants:
        offered = set()
        found = False
        # every variant set of that name under the default prim that has the variant (top down, so nested sets appear
        # as they are chosen); a nested asset's own set without it keeps its selection
        for prim in Usd.PrimRange(root):
            sets = prim.GetVariantSets()
            if sets.HasVariantSet(name):
                names = sets.GetVariantSet(name).GetVariantNames()
                offered.update(names)
                if value in names:
                    sets.GetVariantSet(name).SetVariantSelection(value)
                    found = True
        if not found:
            raise RuntimeError(f"no variant {name}={value} in {path}" + (f" (offered: {', '.join(sorted(offered))})" if offered else ""))
    for name, value in primvars:
        type_name = Sdf.ValueTypeNames.Float if isinstance(value, float) else Sdf.ValueTypeNames.Float3 if len(value) == 3 else Sdf.ValueTypeNames.Float4
        UsdGeom.PrimvarsAPI(root).CreatePrimvar(name, type_name, UsdGeom.Tokens.constant).Set(value)
    return stage, root


def connected_shader(shader_input):
    if not shader_input or not shader_input.HasConnectedSource():
        return None
    source, _, _ = shader_input.GetConnectedSource()
    return UsdShade.Shader(source.GetPrim())


def primvar_value(mesh_prim, name):
    primvar = UsdGeom.PrimvarsAPI(mesh_prim).FindPrimvarWithInheritance(name)
    if primvar and primvar.HasValue() and primvar.GetInterpolation() == UsdGeom.Tokens.constant:
        value = primvar.Get()
        return value[0] if hasattr(value, "__len__") and len(value) and hasattr(value[0], "__len__") else value
    return None


def evaluate_input(shader, name, default, mesh_prim):
    """(value, texture path or None) of a UsdPreviewSurface input, following one connection"""
    shader_input = shader.GetInput(name)
    if not shader_input:
        return default, None
    source = connected_shader(shader_input)
    if source is not None:
        kind = source.GetIdAttr().Get() or ""
        if kind == "UsdUVTexture":
            file_input = source.GetInput("file")
            asset = file_input.Get() if file_input else None
            path = (asset.resolvedPath or asset.path) if asset else None
            scale = source.GetInput("scale").Get() if source.GetInput("scale") else None
            return (tuple(scale)[: len(default)] if scale is not None and hasattr(default, "__len__") else default), (path if path and os.path.exists(path) else None)
        if kind.startswith("UsdPrimvarReader"):
            varname = source.GetInput("varname").Get() if source.GetInput("varname") else None
            value = primvar_value(mesh_prim, str(varname)) if varname else None
            if value is None and source.GetInput("fallback"):
                value = source.GetInput("fallback").Get()
            return (tuple(value) if hasattr(value, "__len__") else value) if value is not None else default, None
        return default, None
    value = shader_input.Get()
    if value is None:
        return default, None
    return (tuple(value) if hasattr(value, "__len__") else value), None


def evaluate_material(mesh_prim):
    """(rgb, texture path, metallic, roughness, opacity) of the mesh's bound UsdPreviewSurface; its displayColor else"""
    material, _ = UsdShade.MaterialBindingAPI(mesh_prim).ComputeBoundMaterial()
    shader = None
    if material:
        source, _, _ = material.ComputeSurfaceSource()
        if source and source.GetIdAttr().Get() == "UsdPreviewSurface":
            shader = source
    if shader is None:
        color = primvar_value(mesh_prim, "displayColor")
        return (tuple(color) if color is not None else (0.6, 0.6, 0.6)), None, 0.0, 0.6, 1.0
    rgb, texture = evaluate_input(shader, "diffuseColor", (0.18, 0.18, 0.18), mesh_prim)
    metallic, _ = evaluate_input(shader, "metallic", 0.0, mesh_prim)
    roughness, _ = evaluate_input(shader, "roughness", 0.5, mesh_prim)
    opacity, _ = evaluate_input(shader, "opacity", 1.0, mesh_prim)
    return tuple(float(c) for c in rgb[:3]), texture, float(metallic), float(roughness), float(opacity)


def triangulated(mesh):
    """(corner index of each triangle's 3 corners, face of each triangle) from a polygon mesh, as fans"""
    counts = np.asarray(mesh.GetFaceVertexCountsAttr().Get() or [], dtype=np.int64)
    keep = counts >= 3
    starts = np.cumsum(counts) - counts
    faces = np.nonzero(keep)[0]
    tris_per_face = counts[faces] - 2
    face_of_tri = np.repeat(faces, tris_per_face)
    first = np.repeat(np.cumsum(tris_per_face) - tris_per_face, tris_per_face)
    k = np.arange(len(face_of_tri)) - first + 1
    c0 = starts[face_of_tri]
    return np.stack([c0, c0 + k, c0 + k + 1], axis=1), face_of_tri


def corner_values(primvar, indices, corners, face_of_tri):
    values = np.asarray(primvar.ComputeFlattened())
    interpolation = primvar.GetInterpolation()
    if interpolation in (UsdGeom.Tokens.vertex, UsdGeom.Tokens.varying):
        return values[indices[corners]]
    if interpolation == UsdGeom.Tokens.faceVarying:
        return values[corners]
    if interpolation == UsdGeom.Tokens.uniform:
        return np.repeat(values[face_of_tri][:, None], 3, axis=1)
    return np.broadcast_to(values[0], corners.shape + values.shape[1:])


def bake(stage, root):
    """the composed, evaluated meshes (render purpose, visible) as one trimesh scene, one mesh per material, +Z up"""
    xforms = UsdGeom.XformCache()
    images = {}
    groups = {}
    triangles = 0
    sources = {}  # folder of the layer that authors a mesh's points -> its triangles (whose meta.json to credit)
    for prim in Usd.PrimRange(root, Usd.TraverseInstanceProxies()):
        if not prim.IsA(UsdGeom.Mesh):
            continue
        imageable = UsdGeom.Imageable(prim)
        if imageable.ComputeVisibility() == UsdGeom.Tokens.invisible or imageable.ComputePurpose() in (UsdGeom.Tokens.guide, UsdGeom.Tokens.proxy):
            continue
        mesh = UsdGeom.Mesh(prim)
        points = np.asarray(mesh.GetPointsAttr().Get() or [], dtype=np.float64)
        indices = np.asarray(mesh.GetFaceVertexIndicesAttr().Get() or [], dtype=np.int64)
        if len(points) == 0 or len(indices) == 0:
            continue
        corners, face_of_tri = triangulated(mesh)
        if len(corners) == 0:
            continue
        matrix = np.array(xforms.GetLocalToWorldTransform(prim), dtype=np.float64).T  # USD is row-vector
        world = points @ matrix[:3, :3].T + matrix[:3, 3]
        if (mesh.GetOrientationAttr().Get() == UsdGeom.Tokens.leftHanded) != (np.linalg.det(matrix[:3, :3]) < 0):
            corners = corners[:, ::-1]
        vertices = world[indices[corners]].reshape(-1, 3)
        rgb, texture, metallic, roughness, opacity = evaluate_material(prim)
        uv = None
        if texture:
            st = UsdGeom.PrimvarsAPI(prim).FindPrimvarWithInheritance("st")
            uv = corner_values(st, indices, corners, face_of_tri).reshape(-1, 2) if st and st.HasValue() else np.zeros((len(vertices), 2))
        key = (rgb, texture, round(metallic, 3), round(roughness, 3), round(opacity, 3))
        groups.setdefault(key, []).append((vertices, uv))
        triangles += len(corners)
        stack = mesh.GetPointsAttr().GetPropertyStack(Usd.TimeCode.Default())
        if stack and stack[0].layer.realPath:
            folder = os.path.dirname(stack[0].layer.realPath)
            sources[folder] = sources.get(folder, 0) + len(corners)
    scene = trimesh.Scene()
    for index, ((rgb, texture, metallic, roughness, opacity), pieces) in enumerate(groups.items()):
        vertices = np.vstack([v for v, _ in pieces])
        faces = np.arange(len(vertices)).reshape(-1, 3)
        if texture and texture not in images:
            images[texture] = Image.open(texture)
        material = trimesh.visual.material.PBRMaterial(
            name=f"m{index}",
            baseColorFactor=[*rgb, opacity],
            baseColorTexture=images.get(texture) if texture else None,
            metallicFactor=metallic,
            roughnessFactor=roughness,
            doubleSided=True,
            alphaMode="BLEND" if opacity < 1.0 else None,
        )
        uv = np.vstack([u for _, u in pieces]) if texture else None
        scene.add_geometry(trimesh.Trimesh(vertices, faces, visual=trimesh.visual.TextureVisuals(uv=uv, material=material), process=False), geom_name=f"g{index}")
    return scene, triangles, sources


def to_usd(path, work_dir):
    if os.path.splitext(path)[1].lower() in USD_EXTENSIONS:
        return path
    out = os.path.join(work_dir, "model.usda")
    result = subprocess.run([sys.executable, os.path.join(HERE, "mesh_to_usd.py"), path, out], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"mesh-to-usd could not convert {path}:\n{result.stderr}")
    return out


def main():
    parser = argparse.ArgumentParser(prog="render-preview", description=__doc__.split("\n\n")[0])
    parser.add_argument("model", help=".usd/.usda/.usdc/.usdz, or anything mesh-to-usd reads (.glb, .obj, .fbx, ...)")
    parser.add_argument("-o", "--out", required=True, help="output image (.png or .jpg)")
    parser.add_argument("--views", default="3q", help=f"comma separated, side by side: {', '.join(VIEWS)} (default 3q; 3q looks at the front-left)")
    parser.add_argument("--size", default="512", help="each view's size in pixels: N or WxH (default 512)")
    parser.add_argument("--variant", action="append", default=[], metavar="SET=NAME", help="a variant selection, e.g. lod=low (repeatable)")
    parser.add_argument("--primvar", action="append", default=[], metavar="NAME=V[,V,V]", help="a constant primvar on the default prim, e.g. body_color=0.8,0.1,0.1 (repeatable)")
    parser.add_argument("--samples", type=int, default=32, help="render samples (default 32)")
    parser.add_argument("--no-marker", action="store_true", help="leave out the +X front arrow")
    args = parser.parse_args()

    views = [v.strip() for v in args.views.split(",") if v.strip()]
    for view in views:
        if view not in VIEWS:
            parser.error(f"unknown view {view} (views: {', '.join(VIEWS)})")
    width, _, height = args.size.lower().partition("x")
    size = (int(width), int(height or width))
    try:
        variants = [tuple(item.split("=", 1)) for item in args.variant]
        primvars = [(name, parse_value(value)) for name, value in (item.split("=", 1) for item in args.primvar)]
    except ValueError:
        parser.error("--variant takes SET=NAME, --primvar NAME=numbers")

    work = tempfile.mkdtemp(prefix="render_preview_")
    try:
        stage, root = open_stage(to_usd(args.model, work), variants, primvars)
        scene, triangles, sources = bake(stage, root)
        if triangles == 0:
            raise RuntimeError(f"no visible meshes in {args.model}")
        lo, hi = scene.bounds
        # glTF is +Y up: hand Blender the +Z up meshes turned that way (its importer turns them back)
        scene.apply_transform(trimesh.transformations.rotation_matrix(-np.pi / 2, (1, 0, 0)))
        glb = os.path.join(work, "baked.glb")
        scene.export(glb)
        job = {"glb": glb, "views": views, "size": size, "samples": args.samples, "marker": not args.no_marker, "prefix": os.path.join(work, "view")}
        job_path = os.path.join(work, "job.json")
        with open(job_path, "w") as file:
            json.dump(job, file)
        result = subprocess.run(
            [find_blender(), "-b", "--factory-startup", "--python-exit-code", "1", "--python", os.path.join(HERE, "blender_preview.py"), "--", job_path],
            capture_output=True, text=True,
        )
        if result.returncode != 0 or not all(os.path.exists(f"{job['prefix']}_{v}.png") for v in views):
            raise RuntimeError(f"Blender failed:\n{result.stdout[-3000:]}\n{result.stderr[-3000:]}")
        frames = [Image.open(f"{job['prefix']}_{v}.png").convert("RGB") for v in views]
        sheet = Image.new("RGB", (size[0] * len(frames), size[1]))
        for index, frame in enumerate(frames):
            sheet.paste(frame, (index * size[0], 0))
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        sheet.save(args.out, quality=92)
    except RuntimeError as error:
        print(f"render-preview: {error}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)

    info = {"name": os.path.basename(os.path.dirname(os.path.abspath(args.model))) if os.path.basename(args.model).startswith("model") else os.path.splitext(os.path.basename(args.model))[0],
            "model": os.path.abspath(args.model), "triangles": int(triangles), "size_m": [round(float(v), 3) for v in hi - lo],
            "views": views, "variants": dict(variants), "primvars": {k: v for k, v in primvars}}
    # credit the asset whose geometry is shown (a lod variant can reference another asset's model): the meta.json
    # beside the layer authoring most of the rendered triangles, else beside the model
    folders = sorted(sources, key=sources.get, reverse=True) + [os.path.dirname(os.path.abspath(args.model))]
    meta_path = next((os.path.join(f, "meta.json") for f in folders if os.path.exists(os.path.join(f, "meta.json"))), "")
    if os.path.realpath(os.path.dirname(meta_path) or ".") != os.path.realpath(os.path.dirname(os.path.abspath(args.model))):
        info["geometry_from"] = os.path.basename(os.path.dirname(meta_path))
    if os.path.exists(meta_path):
        try:
            meta = json.load(open(meta_path))
            info.update({k: meta[k] for k in ("source", "license", "author", "url") if k in meta})
            if meta.get("name"):
                info["title"] = meta["name"]
        except (OSError, ValueError):
            pass
    with open(os.path.splitext(args.out)[0] + ".json", "w") as file:
        json.dump(info, file, indent=1)
    print(f"render-preview: wrote {args.out} ({triangles:,} triangles, {' '.join(views)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
