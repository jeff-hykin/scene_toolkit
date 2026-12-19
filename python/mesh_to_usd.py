"""mesh-to-usd: turn an .obj/.glb/.gltf/.ply/.stl/.off into a USD file.

Keeps the scene graph (one Xform per node), vertex colors, base colors and base
color textures. With --collision-hulls each mesh also gets a set of convex hulls
from CoACD carrying UsdPhysics.CollisionAPI, so a simulator collides with the
hulls and draws the original mesh.
"""

import argparse
import os
import re
import shutil
import sys
import tempfile

import numpy as np
import trimesh
from pxr import Gf, Sdf, Usd, UsdGeom, UsdPhysics, UsdShade, UsdUtils, Vt


def safe_name(name, used):
    name = re.sub(r"[^A-Za-z0-9_]", "_", str(name or "mesh"))
    if not name or name[0].isdigit():
        name = "_" + name
    base = name
    index = 1
    while name in used:
        name = f"{base}_{index}"
        index += 1
    used.add(name)
    return name


def rgba_of(color):
    color = np.asarray(color, dtype=np.float64).reshape(-1)
    if color.max() > 1.0:
        color = color / 255.0
    if color.size == 3:
        color = np.append(color, 1.0)
    return color[:4]


def material_info(mesh):
    """(base_rgba or None, PIL image or None) for a trimesh mesh's material."""
    visual = mesh.visual
    material = getattr(visual, "material", None)
    if material is None:
        return None, None
    if hasattr(material, "baseColorFactor") or hasattr(material, "baseColorTexture"):
        factor = getattr(material, "baseColorFactor", None)
        return (rgba_of(factor) if factor is not None else None), getattr(material, "baseColorTexture", None)
    # SimpleMaterial (obj/mtl)
    diffuse = getattr(material, "diffuse", None)
    return (rgba_of(diffuse) if diffuse is not None else None), getattr(material, "image", None)


def write_mesh(stage, path, mesh, texture_dir, texture_prefix, used_materials):
    usd_mesh = UsdGeom.Mesh.Define(stage, path)
    vertices = np.asarray(mesh.vertices, dtype=np.float32)
    faces = np.asarray(mesh.faces, dtype=np.int32)
    usd_mesh.CreatePointsAttr(Vt.Vec3fArray.FromNumpy(vertices))
    usd_mesh.CreateFaceVertexCountsAttr(Vt.IntArray.FromNumpy(np.full(len(faces), 3, dtype=np.int32)))
    usd_mesh.CreateFaceVertexIndicesAttr(Vt.IntArray.FromNumpy(faces.reshape(-1)))
    usd_mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    usd_mesh.CreateNormalsAttr(Vt.Vec3fArray.FromNumpy(np.asarray(mesh.vertex_normals, dtype=np.float32)))
    usd_mesh.SetNormalsInterpolation(UsdGeom.Tokens.vertex)
    lo, hi = vertices.min(axis=0), vertices.max(axis=0)
    usd_mesh.CreateExtentAttr([Gf.Vec3f(*map(float, lo)), Gf.Vec3f(*map(float, hi))])

    primvars = UsdGeom.PrimvarsAPI(usd_mesh)
    visual = mesh.visual
    if visual.kind == "vertex":
        colors = np.asarray(visual.vertex_colors, dtype=np.float32)[:, :4] / 255.0
        usd_mesh.CreateDisplayColorPrimvar(UsdGeom.Tokens.vertex).Set(Vt.Vec3fArray.FromNumpy(colors[:, :3]))
        if (colors[:, 3] < 1.0).any():
            usd_mesh.CreateDisplayOpacityPrimvar(UsdGeom.Tokens.vertex).Set(Vt.FloatArray.FromNumpy(colors[:, 3]))
        return usd_mesh
    if visual.kind == "face":
        colors = np.asarray(visual.face_colors, dtype=np.float32)[:, :4] / 255.0
        usd_mesh.CreateDisplayColorPrimvar(UsdGeom.Tokens.uniform).Set(Vt.Vec3fArray.FromNumpy(colors[:, :3]))
        return usd_mesh

    base_rgba, image = material_info(mesh)
    uv = getattr(visual, "uv", None)
    has_texture = image is not None and uv is not None and len(uv) == len(vertices)
    if base_rgba is None and not has_texture:
        return usd_mesh
    if base_rgba is None:
        base_rgba = np.array([1.0, 1.0, 1.0, 1.0])
    usd_mesh.CreateDisplayColorPrimvar(UsdGeom.Tokens.constant).Set([Gf.Vec3f(*map(float, base_rgba[:3]))])

    material_path = f"/Looks/{safe_name(usd_mesh.GetPrim().GetName() + '_mat', used_materials)}"
    material = UsdShade.Material.Define(stage, material_path)
    shader = UsdShade.Shader.Define(stage, f"{material_path}/PreviewSurface")
    shader.CreateIdAttr("UsdPreviewSurface")
    shader.CreateInput("roughness", Sdf.ValueTypeNames.Float).Set(0.6)
    shader.CreateInput("metallic", Sdf.ValueTypeNames.Float).Set(0.0)
    if base_rgba[3] < 1.0:
        shader.CreateInput("opacity", Sdf.ValueTypeNames.Float).Set(float(base_rgba[3]))
    material.CreateSurfaceOutput().ConnectToSource(shader.ConnectableAPI(), "surface")
    if has_texture:
        primvars.CreatePrimvar("st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.vertex).Set(
            Vt.Vec2fArray.FromNumpy(np.asarray(uv, dtype=np.float32))
        )
        os.makedirs(texture_dir, exist_ok=True)
        file_name = f"{texture_prefix}_{usd_mesh.GetPrim().GetName()}.png"
        image.save(os.path.join(texture_dir, file_name))
        reader = UsdShade.Shader.Define(stage, f"{material_path}/stReader")
        reader.CreateIdAttr("UsdPrimvarReader_float2")
        reader.CreateInput("varname", Sdf.ValueTypeNames.String).Set("st")
        texture = UsdShade.Shader.Define(stage, f"{material_path}/baseColorTexture")
        texture.CreateIdAttr("UsdUVTexture")
        texture.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(f"./{os.path.basename(texture_dir)}/{file_name}")
        texture.CreateInput("sourceColorSpace", Sdf.ValueTypeNames.Token).Set("sRGB")
        texture.CreateInput("wrapS", Sdf.ValueTypeNames.Token).Set("repeat")
        texture.CreateInput("wrapT", Sdf.ValueTypeNames.Token).Set("repeat")
        texture.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(*map(float, base_rgba)))
        texture.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(reader.ConnectableAPI(), "result")
        texture.CreateOutput("rgb", Sdf.ValueTypeNames.Float3)
        shader.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).ConnectToSource(texture.ConnectableAPI(), "rgb")
    else:
        shader.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(*map(float, base_rgba[:3])))
    UsdShade.MaterialBindingAPI.Apply(usd_mesh.GetPrim()).Bind(material)
    return usd_mesh


def write_hulls(stage, parent_path, mesh, threshold, max_hulls, used):
    import coacd

    coacd.set_log_level("error")
    parts = coacd.run_coacd(
        coacd.Mesh(np.asarray(mesh.vertices, dtype=np.float64), np.asarray(mesh.faces, dtype=np.int64)),
        threshold=threshold,
        max_convex_hull=max_hulls,
    )
    group = UsdGeom.Scope.Define(stage, f"{parent_path}/{safe_name('collision', used)}")
    for index, (vertices, faces) in enumerate(parts):
        hull = UsdGeom.Mesh.Define(stage, f"{group.GetPath()}/hull_{index}")
        hull.CreatePointsAttr(Vt.Vec3fArray.FromNumpy(np.asarray(vertices, dtype=np.float32)))
        faces = np.asarray(faces, dtype=np.int32)
        hull.CreateFaceVertexCountsAttr(Vt.IntArray.FromNumpy(np.full(len(faces), 3, dtype=np.int32)))
        hull.CreateFaceVertexIndicesAttr(Vt.IntArray.FromNumpy(faces.reshape(-1)))
        hull.CreatePurposeAttr(UsdGeom.Tokens.guide)
        UsdPhysics.CollisionAPI.Apply(hull.GetPrim())
        UsdPhysics.MeshCollisionAPI.Apply(hull.GetPrim()).CreateApproximationAttr(UsdPhysics.Tokens.convexHull)
    return len(parts)


def to_gf_matrix(matrix):
    # trimesh is column-vector (row-major M @ p), USD is row-vector, so transpose
    return Gf.Matrix4d(np.asarray(matrix, dtype=np.float64).T.tolist())


def main():
    parser = argparse.ArgumentParser(
        prog="mesh-to-usd",
        description="Convert .obj/.glb/.gltf/.ply/.stl/.off to .usda/.usdc/.usd/.usdz, keeping colors and textures.",
    )
    parser.add_argument("input", help="mesh or scene file trimesh can read")
    parser.add_argument("output", help="output .usda, .usdc, .usd or .usdz")
    parser.add_argument("--up-axis", choices=["Y", "Z"], help="stage up axis (default: Y for glb/gltf, Z otherwise)")
    parser.add_argument("--z-up", action="store_true", help="rotate a Y-up source to Z-up (+90 deg about X) and mark the stage Z-up")
    parser.add_argument("--meters-per-unit", type=float, default=1.0, help="stage metersPerUnit (default 1.0)")
    parser.add_argument("--scale", type=float, default=1.0, help="uniform scale applied on the root prim")
    parser.add_argument("--root", default="Root", help="name of the default prim (default Root)")
    parser.add_argument("--collision-hulls", action="store_true", help="add CoACD convex hulls with UsdPhysics.CollisionAPI per mesh")
    parser.add_argument("--collision-mesh", action="store_true", help="collide with each render mesh directly (convexDecomposition approximation)")
    parser.add_argument("--threshold", type=float, default=0.05, help="CoACD concavity threshold, 0.01 fine .. 1 coarse (default 0.05)")
    parser.add_argument("--max-hulls", type=int, default=-1, help="CoACD max hulls per mesh, -1 = no limit")
    parser.add_argument("--rigid-body", action="store_true", help="apply RigidBodyAPI + MassAPI to the root (a dynamic object)")
    parser.add_argument("--mass", type=float, help="mass in kg for --rigid-body (default: let the simulator use density)")
    args = parser.parse_args()

    extension = os.path.splitext(args.output)[1].lower()
    if extension not in (".usda", ".usdc", ".usd", ".usdz"):
        parser.error("output must end in .usda, .usdc, .usd or .usdz")
    source_extension = os.path.splitext(args.input)[1].lower()

    scene = trimesh.load(args.input, force="scene", process=False)
    if len(scene.geometry) == 0:
        print(f"mesh-to-usd: no meshes in {args.input}", file=sys.stderr)
        return 1

    usdz_temp = None
    layer_path = args.output
    if extension == ".usdz":
        usdz_temp = tempfile.mkdtemp(prefix="mesh_to_usd_")
        layer_path = os.path.join(usdz_temp, os.path.splitext(os.path.basename(args.output))[0] + ".usdc")
    out_dir = os.path.dirname(os.path.abspath(layer_path))
    stem = os.path.splitext(os.path.basename(layer_path))[0]
    texture_dir = os.path.join(out_dir, f"{stem}_textures")

    stage = Usd.Stage.CreateNew(layer_path)
    up = "Z" if args.z_up else (args.up_axis or ("Y" if source_extension in (".glb", ".gltf") else "Z"))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z if up == "Z" else UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, args.meters_per_unit)
    root = UsdGeom.Xform.Define(stage, f"/{safe_name(args.root, set())}")
    stage.SetDefaultPrim(root.GetPrim())
    root_ops = UsdGeom.XformCommonAPI(root)
    if args.z_up:
        root_ops.SetRotate(Gf.Vec3f(90, 0, 0))
    if args.scale != 1.0:
        root_ops.SetScale(Gf.Vec3f(args.scale, args.scale, args.scale))

    used_prims = {}
    used_materials = set()
    graph = scene.graph
    hull_count = 0
    mesh_count = 0

    def walk(node, parent_path):
        nonlocal hull_count, mesh_count
        for child in graph.transforms.children.get(node, []):
            matrix, geometry_name = graph.get(frame_to=child, frame_from=node)
            names = used_prims.setdefault(parent_path, set())
            xform = UsdGeom.Xform.Define(stage, f"{parent_path}/{safe_name(child, names)}")
            if not np.allclose(matrix, np.eye(4)):
                xform.AddTransformOp().Set(to_gf_matrix(matrix))
            xform_path = str(xform.GetPath())
            child_names = used_prims.setdefault(xform_path, set())
            if geometry_name is not None and geometry_name in scene.geometry:
                mesh = scene.geometry[geometry_name]
                if isinstance(mesh, trimesh.Trimesh) and len(mesh.faces) > 0:
                    usd_mesh = write_mesh(
                        stage, f"{xform_path}/{safe_name(geometry_name, child_names)}", mesh,
                        texture_dir, stem, used_materials,
                    )
                    mesh_count += 1
                    if args.collision_mesh:
                        UsdPhysics.CollisionAPI.Apply(usd_mesh.GetPrim())
                        UsdPhysics.MeshCollisionAPI.Apply(usd_mesh.GetPrim()).CreateApproximationAttr(
                            UsdPhysics.Tokens.convexDecomposition
                        )
                    if args.collision_hulls:
                        hull_count += write_hulls(stage, xform_path, mesh, args.threshold, args.max_hulls, child_names)
            walk(child, xform_path)

    walk(graph.base_frame, str(root.GetPath()))

    if args.rigid_body:
        UsdPhysics.RigidBodyAPI.Apply(root.GetPrim())
        mass_api = UsdPhysics.MassAPI.Apply(root.GetPrim())
        if args.mass is not None:
            mass_api.CreateMassAttr(args.mass)

    stage.GetRootLayer().Save()
    if usdz_temp is not None:
        ok = UsdUtils.CreateNewUsdzPackage(Sdf.AssetPath(layer_path), os.path.abspath(args.output))
        shutil.rmtree(usdz_temp, ignore_errors=True)
        if not ok:
            print("mesh-to-usd: could not write the usdz package", file=sys.stderr)
            return 1

    extra = f", {hull_count} collision hulls" if args.collision_hulls else ""
    print(f"mesh-to-usd: wrote {args.output} ({mesh_count} meshes{extra}, up axis {up})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
