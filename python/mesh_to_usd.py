"""mesh-to-usd: turn a mesh or scene file into a USD that is +Z up and in meters.

Every output has upAxis = "Z" and metersPerUnit = 1, whatever the input's own convention:
  .glb/.gltf      +Y up, meters (the glTF spec), turned +90 deg about X
  .obj            +Y up (the usual convention, none is written in the file), meters
  .fbx            its GlobalSettings (UpAxis, UpAxisSign, UnitScaleFactor), read from the file; converted by assimp
  .dae and other assimp formats   converted by assimp, which brings them to +Y up
  .ply/.stl/.off  +Z up, meters (scanner/CAD habit; they record nothing)
  .usd/.usda/.usdc/.usdz   their own upAxis and metersPerUnit
--up and --unit override what the file says (for files that lie), --front also turns the model about Z so its front
faces +X.

The correction sits on the default prim's children, never on the default prim itself, so a scene that references the
file and sets its own pose/scale on the reference keeps it. Materials live under the default prim (<root>/Looks), one
per source material and named after it; each texture is written once, in its original format.

Keeps the scene graph (one Xform per node), vertex colors, base colors, metallic/roughness factors and textures, normal maps and base color
textures. With --collision-hulls each mesh also gets a set of convex hulls from CoACD carrying UsdPhysics.CollisionAPI,
so a simulator collides with the hulls and draws the original mesh.
"""

import argparse
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile

import numpy as np
import trimesh
from pxr import Gf, Sdf, Tf, Usd, UsdGeom, UsdPhysics, UsdShade, UsdUtils, Vt

USD_EXTENSIONS = (".usd", ".usda", ".usdc", ".usdz")
TRIMESH_EXTENSIONS = (".glb", ".gltf", ".obj", ".ply", ".stl", ".off")
UNITS = {"m": 1.0, "cm": 0.01, "mm": 0.001, "in": 0.0254, "ft": 0.3048}
AXES = {"x": (1, 0, 0), "y": (0, 1, 0), "z": (0, 0, 1)}


def safe_name(name, used):
    name = Tf.MakeValidIdentifier(str(name or "mesh"))
    base = name
    index = 1
    while name in used:
        name = f"{base}_{index}"
        index += 1
    used.add(name)
    return name


def axis_vector(text):
    text = text.lower().strip()
    sign = -1.0 if text.startswith("-") else 1.0
    return sign * np.array(AXES[text.lstrip("+-")], dtype=np.float64)


def unit_of(text):
    """meters per unit from 'cm', 'mm', ... or a number"""
    text = str(text).strip().lower()
    if text in UNITS:
        return UNITS[text]
    value = float(text)
    if value <= 0:
        raise ValueError(f"a unit must be positive, got {text}")
    return value


def rotation_between(a, b):
    """3x3 rotation turning unit vector a onto unit vector b (the smallest turn; half a turn about X when opposite)"""
    a = a / np.linalg.norm(a)
    b = b / np.linalg.norm(b)
    cross = np.cross(a, b)
    dot = float(np.dot(a, b))
    if np.linalg.norm(cross) < 1e-9:
        if dot > 0:
            return np.eye(3)
        # opposite: half a turn about an axis perpendicular to a
        perpendicular = np.cross(a, [1.0, 0.0, 0.0])
        if np.linalg.norm(perpendicular) < 1e-9:
            perpendicular = np.cross(a, [0.0, 1.0, 0.0])
        perpendicular /= np.linalg.norm(perpendicular)
        return 2.0 * np.outer(perpendicular, perpendicular) - np.eye(3)
    skew = np.array([[0, -cross[2], cross[1]], [cross[2], 0, -cross[0]], [-cross[1], cross[0], 0]])
    return np.eye(3) + skew + skew @ skew * (1.0 / (1.0 + dot))


def correction_matrix(up, front, meters_per_unit, scale, undo=None):
    """4x4 (column-vector) turning the source frame +Z up, front +X if given, and scaling it to meters (after undo, a
    3x3 that takes the geometry back to the file's own axes)"""
    rotation = rotation_between(axis_vector(up), np.array([0.0, 0.0, 1.0])) @ (np.eye(3) if undo is None else undo)
    if front is not None:
        facing = rotation_between(axis_vector(up), np.array([0.0, 0.0, 1.0])) @ axis_vector(front)
        if abs(facing[2]) > 0.99:
            raise ValueError(f"--front {front} is the up axis")
        yaw = -math.atan2(facing[1], facing[0])
        rotation = np.array([[math.cos(yaw), -math.sin(yaw), 0], [math.sin(yaw), math.cos(yaw), 0], [0, 0, 1]]) @ rotation
    matrix = np.eye(4)
    matrix[:3, :3] = rotation * (meters_per_unit * scale)
    return matrix


def fbx_global_settings(path):
    """(up axis like '+y', meters per unit) from an FBX file's GlobalSettings, ascii or binary; None where absent"""
    with open(path, "rb") as file:
        data = file.read()

    def integer(name):
        if data.startswith(b"Kaydara FBX Binary"):
            # P record: S<len>name S<len>type S<len>label S<len>flags then I<int32>
            match = re.search(re.escape(b"S" + struct.pack("<I", len(name)) + name.encode()), data)
            if not match:
                return None
            at = match.end()
            for _ in range(3):
                if data[at:at + 1] != b"S":
                    return None
                at += 5 + struct.unpack("<I", data[at + 1:at + 5])[0]
            code = data[at:at + 1]
            if code == b"I":
                return struct.unpack("<i", data[at + 1:at + 5])[0]
            if code == b"D":
                return struct.unpack("<d", data[at + 1:at + 9])[0]
            return None
        match = re.search(rb'P:\s*"' + name.encode() + rb'"\s*,[^,]*,[^,]*,[^,]*,\s*([-0-9.eE+]+)', data)
        return float(match.group(1)) if match else None

    axis, sign, unit_cm = integer("UpAxis"), integer("UpAxisSign"), integer("UnitScaleFactor")
    up = None
    if axis is not None:
        up = ("-" if (sign or 1) < 0 else "+") + "xyz"[int(axis)]
    return up, (float(unit_cm) / 100.0 if unit_cm else None)


def assimp_to_glb(path, work_dir):
    assimp = os.environ.get("SCENE_TOOLKIT_ASSIMP") or shutil.which("assimp")
    if not assimp:
        raise RuntimeError(f"{os.path.basename(path)} needs assimp to convert (it is in the scene_toolkit flake)")
    glb = os.path.join(work_dir, "assimp.glb")
    result = subprocess.run([assimp, "export", path, glb, "-fglb2"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if result.returncode != 0 or not os.path.exists(glb):
        raise RuntimeError(f"assimp could not convert {path}:\n{result.stderr}")
    return glb


def source_convention(path, extension):
    """(up, meters per unit, why, axes assimp already turned to +Y or None) for a file by its format's convention"""
    if extension in (".glb", ".gltf"):
        return "+y", 1.0, "glTF is +Y up, meters", None
    if extension == ".obj":
        return "+y", 1.0, "OBJ is conventionally +Y up", None
    if extension == ".fbx":
        # assimp applies the file's axis settings (its output is +Y up) but not its unit
        up, unit = fbx_global_settings(path)
        return "+y", unit or 0.01, f"FBX GlobalSettings: up {up or 'unset'} (assimp turns it +Y), {unit or 0.01:g} m/unit", up or "+y"
    if extension in (".ply", ".stl", ".off"):
        return "+z", 1.0, f"{extension} records no axes, taken as +Z up", None
    if extension in USD_EXTENSIONS:
        stage = Usd.Stage.Open(path)
        up = "+" + UsdGeom.GetStageUpAxis(stage).lower()
        unit = UsdGeom.GetStageMetersPerUnit(stage)
        return up, unit, f"its upAxis {up[1:].upper()}, metersPerUnit {unit:g}", None
    return "+y", 1.0, "converted by assimp to +Y up", "+y"


def rgba_of(color):
    color = np.asarray(color, dtype=np.float64).reshape(-1)
    if color.max() > 1.0:
        color = color / 255.0
    if color.size == 3:
        color = np.append(color, 1.0)
    return color[:4]


def material_info(material):
    """(base_rgba or None, PIL image or None, metallic, roughness) for a trimesh material"""
    if material is None:
        return None, None, None, None
    if hasattr(material, "baseColorFactor") or hasattr(material, "baseColorTexture"):
        # glTF's defaults where a factor is absent: base color white, metallic 1, roughness 1
        factor = getattr(material, "baseColorFactor", None)
        metallic = getattr(material, "metallicFactor", None)
        roughness = getattr(material, "roughnessFactor", None)
        return (
            rgba_of(factor) if factor is not None else np.array([1.0, 1.0, 1.0, 1.0]),
            getattr(material, "baseColorTexture", None),
            1.0 if metallic is None else metallic,
            1.0 if roughness is None else roughness,
        )
    # SimpleMaterial (obj/mtl)
    diffuse = getattr(material, "diffuse", None)
    return (rgba_of(diffuse) if diffuse is not None else None), getattr(material, "image", None), None, None


class Writer:
    """Writes meshes into a stage, one Material per source material and one file per source texture"""

    def __init__(self, stage, looks_path, texture_dir):
        self.stage = stage
        self.looks_path = looks_path
        self.texture_dir = texture_dir
        self.materials = {}  # id(source material) -> UsdShade.Material
        self.material_names = set()
        self.textures = {}  # id(PIL image) -> relative path
        self.texture_names = set()
        self.keep_alive = []  # source objects whose ids are keys above
        self.turned = 0  # triangles turned to face the way their normals do

    def texture_file(self, image, hint):
        known = self.textures.get(id(image))
        if known:
            return known
        os.makedirs(self.texture_dir, exist_ok=True)
        fp = getattr(image, "fp", None)
        original = fp.getvalue() if hasattr(fp, "getvalue") else None
        extension = {"JPEG": ".jpg", "PNG": ".png"}.get(image.format or "", ".png")
        name = safe_name(hint, self.texture_names) + extension
        target = os.path.join(self.texture_dir, name)
        if original and image.format in ("JPEG", "PNG"):
            with open(target, "wb") as file:
                file.write(original)  # the bytes as shipped, not re-encoded
        else:
            image.save(target)
        self.keep_alive.append(image)
        self.textures[id(image)] = f"./{os.path.basename(self.texture_dir)}/{name}"
        return self.textures[id(image)]

    def material(self, source):
        key = id(source)
        if key in self.materials:
            return self.materials[key]
        base_rgba, image, metallic, roughness = material_info(source)
        use_texture = image is not None
        if source is None:
            self.materials[key] = None
            return None
        # every source material is written (and bound), even one that only has defaults
        if base_rgba is None:
            base_rgba = np.array([1.0, 1.0, 1.0, 1.0])
        source_name = getattr(source, "name", None) or "material"
        UsdGeom.Scope.Define(self.stage, self.looks_path)
        material = UsdShade.Material.Define(self.stage, f"{self.looks_path}/{safe_name(source_name, self.material_names)}")
        material.GetPrim().SetCustomDataByKey("sourceName", str(source_name))
        path = material.GetPath()
        shader = UsdShade.Shader.Define(self.stage, path.AppendChild("PreviewSurface"))
        shader.CreateIdAttr("UsdPreviewSurface")
        shader.CreateInput("roughness", Sdf.ValueTypeNames.Float).Set(float(0.6 if roughness is None else roughness))
        shader.CreateInput("metallic", Sdf.ValueTypeNames.Float).Set(float(0.0 if metallic is None else metallic))
        # glTF alphaMode: OPAQUE ignores alpha; MASK cuts out where alpha < alphaCutoff (default 0.5: leaf cards,
        # fences); BLEND is see-through by alpha (glass). Alpha is the base color factor's times the texture's
        alpha_mode = str(getattr(source, "alphaMode", None) or "OPAQUE").upper()
        textured_alpha = use_texture and (getattr(image, "mode", "") in ("RGBA", "LA", "PA") or "transparency" in getattr(image, "info", {}))
        if alpha_mode in ("MASK", "BLEND") and (base_rgba[3] < 1.0 or textured_alpha):
            shader.CreateInput("opacity", Sdf.ValueTypeNames.Float).Set(float(base_rgba[3]))
            if alpha_mode == "MASK":
                cutoff = getattr(source, "alphaCutoff", None)
                shader.CreateInput("opacityThreshold", Sdf.ValueTypeNames.Float).Set(float(0.5 if cutoff is None else cutoff))
        elif base_rgba[3] < 1.0:
            # a translucent base color factor under OPAQUE (glTF says ignore it, but library cars ship their glass so)
            # or from an obj/mtl diffuse: see-through as authored, as before
            shader.CreateInput("opacity", Sdf.ValueTypeNames.Float).Set(float(base_rgba[3]))
        material.CreateSurfaceOutput().ConnectToSource(shader.ConnectableAPI(), "surface")
        if use_texture:
            reader = UsdShade.Shader.Define(self.stage, path.AppendChild("stReader"))
            reader.CreateIdAttr("UsdPrimvarReader_float2")
            reader.CreateInput("varname", Sdf.ValueTypeNames.String).Set("st")
            texture = UsdShade.Shader.Define(self.stage, path.AppendChild("baseColorTexture"))
            texture.CreateIdAttr("UsdUVTexture")
            texture.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(self.texture_file(image, source_name))
            texture.CreateInput("sourceColorSpace", Sdf.ValueTypeNames.Token).Set("sRGB")
            texture.CreateInput("wrapS", Sdf.ValueTypeNames.Token).Set("repeat")
            texture.CreateInput("wrapT", Sdf.ValueTypeNames.Token).Set("repeat")
            texture.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(*map(float, base_rgba)))
            texture.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(reader.ConnectableAPI(), "result")
            texture.CreateOutput("rgb", Sdf.ValueTypeNames.Float3)
            shader.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).ConnectToSource(texture.ConnectableAPI(), "rgb")
            if shader.GetInput("opacity") and textured_alpha:
                # the texture's alpha (times the factor's, through scale.a) drives opacity
                texture.CreateOutput("a", Sdf.ValueTypeNames.Float)
                shader.GetInput("opacity").ConnectToSource(texture.ConnectableAPI(), "a")
        else:
            shader.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(*map(float, base_rgba[:3])))
        # glTF's metallicRoughnessTexture (G roughness, B metallic) times the factors, and its tangent-space normal map
        metal_rough = getattr(source, "metallicRoughnessTexture", None)
        normal_map = getattr(source, "normalTexture", None)
        if metal_rough is not None or normal_map is not None:
            reader = UsdShade.Shader.Define(self.stage, path.AppendChild("stReader"))
            reader.CreateIdAttr("UsdPrimvarReader_float2")
            reader.CreateInput("varname", Sdf.ValueTypeNames.String).Set("st")

            def raw_texture(name, image, scale, bias):
                texture = UsdShade.Shader.Define(self.stage, path.AppendChild(name))
                texture.CreateIdAttr("UsdUVTexture")
                texture.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(self.texture_file(image, f"{source_name}_{name}"))
                texture.CreateInput("sourceColorSpace", Sdf.ValueTypeNames.Token).Set("raw")
                texture.CreateInput("wrapS", Sdf.ValueTypeNames.Token).Set("repeat")
                texture.CreateInput("wrapT", Sdf.ValueTypeNames.Token).Set("repeat")
                texture.CreateInput("scale", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(*scale))
                texture.CreateInput("bias", Sdf.ValueTypeNames.Float4).Set(Gf.Vec4f(*bias))
                texture.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(reader.ConnectableAPI(), "result")
                return texture

            if metal_rough is not None:
                texture = raw_texture("metallicRoughnessTexture", metal_rough, (1.0, float(roughness), float(metallic), 1.0), (0, 0, 0, 0))
                texture.CreateOutput("g", Sdf.ValueTypeNames.Float)
                texture.CreateOutput("b", Sdf.ValueTypeNames.Float)
                shader.GetInput("roughness").ConnectToSource(texture.ConnectableAPI(), "g")
                shader.GetInput("metallic").ConnectToSource(texture.ConnectableAPI(), "b")
            if normal_map is not None:
                texture = raw_texture("normalTexture", normal_map, (2, 2, 2, 1), (-1, -1, -1, 0))
                texture.CreateOutput("rgb", Sdf.ValueTypeNames.Float3)
                shader.CreateInput("normal", Sdf.ValueTypeNames.Normal3f).ConnectToSource(texture.ConnectableAPI(), "rgb")
        self.keep_alive.append(source)
        self.materials[key] = (material, base_rgba)
        return self.materials[key]

    def mesh(self, path, mesh, mirrored=False, fix_winding=True):
        usd_mesh = UsdGeom.Mesh.Define(self.stage, path)
        vertices, faces, normals, turned = prepared(mesh, mirrored, fix_winding)
        self.turned += turned
        vertices = vertices.astype(np.float32)
        faces = faces.astype(np.int32)
        usd_mesh.CreatePointsAttr(Vt.Vec3fArray.FromNumpy(vertices))
        usd_mesh.CreateFaceVertexCountsAttr(Vt.IntArray.FromNumpy(np.full(len(faces), 3, dtype=np.int32)))
        usd_mesh.CreateFaceVertexIndicesAttr(Vt.IntArray.FromNumpy(faces.reshape(-1)))
        usd_mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
        usd_mesh.CreateNormalsAttr(Vt.Vec3fArray.FromNumpy(normals.astype(np.float32)))
        usd_mesh.SetNormalsInterpolation(UsdGeom.Tokens.vertex)
        lo, hi = vertices.min(axis=0), vertices.max(axis=0)
        usd_mesh.CreateExtentAttr([Gf.Vec3f(*map(float, lo)), Gf.Vec3f(*map(float, hi))])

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

        uv = getattr(visual, "uv", None)
        has_uv = uv is not None and len(uv) == len(vertices)
        found = self.material(getattr(visual, "material", None))
        if found is None:
            return usd_mesh
        material, base_rgba = found
        usd_mesh.CreateDisplayColorPrimvar(UsdGeom.Tokens.constant).Set([Gf.Vec3f(*map(float, base_rgba[:3]))])
        primvars = UsdGeom.PrimvarsAPI(usd_mesh)
        if has_uv:
            primvars.CreatePrimvar("st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.vertex).Set(
                Vt.Vec2fArray.FromNumpy(np.asarray(uv, dtype=np.float32))
            )
        else:
            # a mesh without texture coordinates on a textured material reads (0, 0), as glTF viewers do
            primvars.CreatePrimvar("st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.constant).Set([Gf.Vec2f(0, 0)])
        UsdShade.MaterialBindingAPI.Apply(usd_mesh.GetPrim()).Bind(material)
        return usd_mesh


MIRROR = np.diag([-1.0, 1.0, 1.0, 1.0])


def prepared(mesh, mirrored, fix_winding):
    """(vertices, faces, normals, triangles turned) for writing: mirrored in x where a mirroring transform above it
    was taken out (so no transform in the output flips handedness), and each triangle whose authored normals all
    point against its winding turned round (the normals carry the shading the model was made with)"""
    vertices = np.asarray(mesh.vertices, dtype=np.float64)
    faces = np.asarray(mesh.faces, dtype=np.int64)
    normals = np.asarray(mesh.vertex_normals, dtype=np.float64)
    if mirrored:
        vertices = vertices * [-1.0, 1.0, 1.0]
        normals = normals * [-1.0, 1.0, 1.0]
        faces = faces[:, ::-1]
    turned = 0
    if fix_winding and len(faces):
        triangles = vertices[faces]
        face_normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
        against = (np.einsum("fcj,fj->fc", normals[faces], face_normals) < 0).all(axis=1)
        turned = int(against.sum())
        if turned:
            faces = faces.copy()
            faces[against] = faces[against][:, ::-1]
    return vertices, faces, normals, turned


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
    # numpy here is column-vector (M @ p), USD is row-vector, so transpose
    return Gf.Matrix4d(np.asarray(matrix, dtype=np.float64).T.tolist())


def prepend_correction(prim, correction):
    """put the correction first in an Xformable prim's op stack (before its own ops)"""
    xformable = UsdGeom.Xformable(prim)
    if not xformable:
        return
    existing = xformable.GetOrderedXformOps()
    op = xformable.AddTransformOp(opSuffix="toZUpMeters")
    op.Set(to_gf_matrix(correction))
    xformable.SetXformOpOrder([op] + list(existing), xformable.GetResetXformStack())


def write_from_usd(stage, root_path, source_path, correction):
    """the source stage's root prims, composed and flattened, under root_path with the correction on each"""
    source = Usd.Stage.Open(source_path)
    flat = source.Flatten()
    layer = stage.GetRootLayer()
    roots = [spec.name for spec in flat.rootPrims]

    # paths that pointed at the source's root prims point under root_path: first to a placeholder (so CopySpec, which
    # moves paths under the prim it copies, leaves them alone and none is moved twice), then to root_path
    placeholder = Sdf.Path("/__scene_toolkit_moving__")

    def remap_paths(target_layer, start, remap):
        def fix(spec_path):
            spec = target_layer.GetObjectAtPath(spec_path)
            for paths in (getattr(spec, "targetPathList", None), getattr(spec, "connectionPathList", None)):
                if paths is not None and paths.GetAddedOrExplicitItems():
                    items = [remap(p) for p in paths.GetAddedOrExplicitItems()]
                    paths.ClearEdits()
                    paths.explicitItems = items

        target_layer.Traverse(start, fix)

    def to_placeholder(path):
        for name in roots:
            if path.HasPrefix(Sdf.Path(f"/{name}")):
                return path.ReplacePrefix(Sdf.Path(f"/{name}"), placeholder.AppendChild(name))
        return path

    remap_paths(flat, Sdf.Path.absoluteRootPath, to_placeholder)
    for name in roots:
        Sdf.CopySpec(flat, Sdf.Path(f"/{name}"), layer, root_path.AppendChild(name))
    remap_paths(layer, root_path, lambda path: path.ReplacePrefix(placeholder, root_path) if path.HasPrefix(placeholder) else path)

    # flattening anchored asset paths (textures) to absolute ones: relative to the output again, so the two can move
    out_dir = os.path.dirname(os.path.abspath(layer.realPath))

    def relative(spec_path):
        spec = layer.GetObjectAtPath(spec_path)
        if isinstance(spec, Sdf.AttributeSpec) and spec.typeName == Sdf.ValueTypeNames.Asset and spec.HasDefaultValue():
            path = spec.default.path if spec.default else ""
            if os.path.isabs(path):
                rel = os.path.relpath(path, out_dir)
                spec.default = Sdf.AssetPath(rel if rel.startswith("..") else f"./{rel}")

    layer.Traverse(root_path, relative)
    for name in roots:
        prepend_correction(stage.GetPrimAtPath(root_path.AppendChild(name)), correction)
    return sum(1 for prim in Usd.PrimRange(stage.GetPrimAtPath(root_path)) if prim.IsA(UsdGeom.Mesh))


def main():
    parser = argparse.ArgumentParser(
        prog="mesh-to-usd",
        description="Convert .glb/.gltf/.obj/.fbx/.ply/.stl/.off/.usd* (or anything assimp reads) to a +Z up, meters "
        ".usda/.usdc/.usd/.usdz, keeping colors and textures. glTF and OBJ are taken as +Y up, FBX and USD by what "
        "they say, PLY/STL/OFF as +Z up.",
    )
    parser.add_argument("input", help="mesh or scene file")
    parser.add_argument("output", help="output .usda, .usdc, .usd or .usdz")
    parser.add_argument("--up", help="the source's up axis when the file is wrong about it: y, z, x, -y, ... (default: the format's convention)")
    parser.add_argument("--unit", help="the source's unit when the file is wrong about it: m, cm, mm, in, ft or meters per unit (default: the format's)")
    parser.add_argument("--front", help="the source's front axis (in its own axes, e.g. +z for glTF's convention): the model is also turned about Z to face +X")
    parser.add_argument("--scale", type=float, default=1.0, help="extra uniform scale (default 1)")
    parser.add_argument("--root", default="Root", help="name of the default prim (default Root)")
    parser.add_argument("--collision-hulls", action="store_true", help="add CoACD convex hulls with UsdPhysics.CollisionAPI per mesh")
    parser.add_argument("--collision-mesh", action="store_true", help="collide with each render mesh directly (convexDecomposition approximation)")
    parser.add_argument("--threshold", type=float, default=0.05, help="CoACD concavity threshold, 0.01 fine .. 1 coarse (default 0.05)")
    parser.add_argument("--max-hulls", type=int, default=-1, help="CoACD max hulls per mesh, -1 = no limit")
    parser.add_argument("--keep-winding", action="store_true", help="leave triangles whose authored normals all point against their winding as they are (default: turn them round)")
    parser.add_argument("--rigid-body", action="store_true", help="apply RigidBodyAPI + MassAPI to the root (a dynamic object)")
    parser.add_argument("--mass", type=float, help="mass in kg for --rigid-body (default: let the simulator use density)")
    # older spellings: --z-up meant a +Y up source, --meters-per-unit the source's unit
    parser.add_argument("--z-up", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--meters-per-unit", help=argparse.SUPPRESS)
    args = parser.parse_args()

    extension = os.path.splitext(args.output)[1].lower()
    if extension not in USD_EXTENSIONS:
        parser.error("output must end in .usda, .usdc, .usd or .usdz")
    if not os.path.exists(args.input):
        parser.error(f"no such file: {args.input}")
    source_extension = os.path.splitext(args.input)[1].lower()

    up, unit, why, assimp_up = source_convention(args.input, source_extension)
    undo = None
    if args.z_up:
        up, why = "+y", "--z-up"
    if args.up or args.front:
        if assimp_up is not None:
            # --up/--front name the file's own axes: take assimp's turn (file up -> +Y) back first
            undo = rotation_between(np.array([0.0, 1.0, 0.0]), axis_vector(assimp_up))
            up = assimp_up
    if args.up:
        up, why = args.up, f"--up {args.up}"
    try:
        if args.meters_per_unit or args.unit:
            unit = unit_of(args.unit or args.meters_per_unit)
            why += f", --unit {args.unit or args.meters_per_unit}"
        axis_vector(up)
        if args.front:
            axis_vector(args.front)
        correction = correction_matrix(up, args.front, unit, args.scale, undo)
    except (KeyError, ValueError) as error:
        parser.error(f"bad --up/--front/--unit: {error}")

    usdz_temp = None
    layer_path = args.output
    if extension == ".usdz":
        usdz_temp = tempfile.mkdtemp(prefix="mesh_to_usd_")
        layer_path = os.path.join(usdz_temp, os.path.splitext(os.path.basename(args.output))[0] + ".usdc")
    out_dir = os.path.dirname(os.path.abspath(layer_path))
    stem = os.path.splitext(os.path.basename(layer_path))[0]
    texture_dir = os.path.join(out_dir, f"{stem}_textures")
    work_dir = tempfile.mkdtemp(prefix="mesh_to_usd_work_")

    try:
        if os.path.exists(layer_path):
            os.remove(layer_path)
        stage = Usd.Stage.CreateNew(layer_path)
        UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
        UsdGeom.SetStageMetersPerUnit(stage, 1.0)
        root = UsdGeom.Xform.Define(stage, f"/{safe_name(args.root, set())}")
        stage.SetDefaultPrim(root.GetPrim())
        root_path = root.GetPath()

        hull_count = 0
        turned = 0
        if source_extension in USD_EXTENSIONS:
            if args.collision_hulls or args.collision_mesh:
                parser.error("--collision-hulls/--collision-mesh take a mesh input, not USD")
            mesh_count = write_from_usd(stage, root_path, args.input, correction)
        else:
            mesh_path = args.input if source_extension in TRIMESH_EXTENSIONS else assimp_to_glb(args.input, work_dir)
            scene = trimesh.load(mesh_path, force="scene", process=False)
            if len(scene.geometry) == 0:
                print(f"mesh-to-usd: no meshes in {args.input}", file=sys.stderr)
                return 1
            writer = Writer(stage, f"{root_path}/Looks", texture_dir)
            used_prims = {str(root_path): {"Looks"}}
            graph = scene.graph
            mesh_count = 0

            def walk(node, parent_path, top, mirrored):
                nonlocal hull_count, mesh_count
                for child in graph.transforms.children.get(node, []):
                    matrix, geometry_name = graph.get(frame_to=child, frame_from=node)
                    if top:
                        # the up/unit/front correction, on the default prim's children
                        matrix = correction @ matrix
                    # a transform that mirrors is written without its mirror (x negated below it instead), so no
                    # transform in the output flips handedness: not every consumer flips the winding for one
                    if mirrored:
                        matrix = MIRROR @ matrix @ MIRROR
                    child_mirrored = mirrored
                    if np.linalg.det(matrix[:3, :3]) < 0:
                        matrix = matrix @ MIRROR
                        child_mirrored = not mirrored
                    names = used_prims.setdefault(parent_path, set())
                    xform = UsdGeom.Xform.Define(stage, f"{parent_path}/{safe_name(child, names)}")
                    if not np.allclose(matrix, np.eye(4)):
                        xform.AddTransformOp().Set(to_gf_matrix(matrix))
                    xform_path = str(xform.GetPath())
                    child_names = used_prims.setdefault(xform_path, set())
                    if geometry_name is not None and geometry_name in scene.geometry:
                        mesh = scene.geometry[geometry_name]
                        if isinstance(mesh, trimesh.Trimesh) and len(mesh.faces) > 0:
                            usd_mesh = writer.mesh(f"{xform_path}/{safe_name(geometry_name, child_names)}", mesh, child_mirrored, not args.keep_winding)
                            if child_mirrored and args.collision_hulls:
                                mesh = mesh.copy()
                                mesh.apply_transform(MIRROR)
                            mesh_count += 1
                            if args.collision_mesh:
                                UsdPhysics.CollisionAPI.Apply(usd_mesh.GetPrim())
                                UsdPhysics.MeshCollisionAPI.Apply(usd_mesh.GetPrim()).CreateApproximationAttr(
                                    UsdPhysics.Tokens.convexDecomposition
                                )
                            if args.collision_hulls:
                                hull_count += write_hulls(stage, xform_path, mesh, args.threshold, args.max_hulls, child_names)
                    walk(child, xform_path, False, child_mirrored)

            walk(graph.base_frame, str(root_path), True, False)
            turned = writer.turned

        if args.rigid_body:
            UsdPhysics.RigidBodyAPI.Apply(root.GetPrim())
            mass_api = UsdPhysics.MassAPI.Apply(root.GetPrim())
            if args.mass is not None:
                mass_api.CreateMassAttr(args.mass)

        stage.GetRootLayer().Save()
        if usdz_temp is not None:
            ok = UsdUtils.CreateNewUsdzPackage(Sdf.AssetPath(layer_path), os.path.abspath(args.output))
            if not ok:
                print("mesh-to-usd: could not write the usdz package", file=sys.stderr)
                return 1
    except RuntimeError as error:
        print(f"mesh-to-usd: {error}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        if usdz_temp is not None:
            shutil.rmtree(usdz_temp, ignore_errors=True)

    extra = f", {hull_count} collision hulls" if args.collision_hulls else ""
    front = f", front {args.front} -> +X" if args.front else ""
    turned_note = f", {turned:,} triangles turned to match their normals" if turned else ""
    print(f"mesh-to-usd: wrote {args.output} ({mesh_count} meshes{extra}{turned_note}); source {why} -> Z up, meters{front}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
