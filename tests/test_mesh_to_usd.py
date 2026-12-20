"""mesh-to-usd always writes +Z up, meters: tall-in-Y glTF/OBJ, Y-up centimeter USD and FBX files all come out tall in
Z, materials survive a reference to the default prim, and each source material/texture is written once.

run: nix run .#test   (or: python tests/test_mesh_to_usd.py with trimesh + usd-core, and assimp on PATH for FBX)
"""

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile

import numpy as np
import trimesh
from PIL import Image
from pxr import Gf, Sdf, Usd, UsdGeom, UsdShade

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
MESH_TO_USD = shlex.split(os.environ.get("MESH_TO_USD") or f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(HERE, '..', 'python', 'mesh_to_usd.py'))}")


def convert(source, output, *flags):
    result = subprocess.run([*MESH_TO_USD, source, output, *flags], capture_output=True, text=True)
    assert result.returncode == 0, f"mesh-to-usd {source} failed:\n{result.stdout}\n{result.stderr}"
    return result.stdout


def bounds(path, prim_path=None):
    stage = Usd.Stage.Open(path)
    assert UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.z, "stage is not Z up"
    assert UsdGeom.GetStageMetersPerUnit(stage) == 1.0, "stage is not in meters"
    prim = stage.GetPrimAtPath(prim_path) if prim_path else stage.GetDefaultPrim()
    box = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render]).ComputeWorldBound(prim).ComputeAlignedRange()
    return np.array(box.GetMin()), np.array(box.GetMax())


def assert_size(path, expected, label, prim_path=None):
    lo, hi = bounds(path, prim_path)
    size = hi - lo
    assert np.allclose(size, expected, atol=1e-3), f"{label}: size {np.round(size, 3)} != {expected}"
    assert abs(lo[2]) < 1e-3, f"{label}: bottom at z={lo[2]:.3f}, not on the ground"


def tall_in_y_with_front_nub():
    """a 0.2 x 1.0 x 0.4 box standing on y=0 (tall in +Y, glTF's up) with a small nub on its +Z face (glTF's front)"""
    body = trimesh.creation.box(extents=(0.2, 1.0, 0.4))
    body.apply_translation((0, 0.5, 0))
    nub = trimesh.creation.box(extents=(0.05, 0.05, 0.1))
    nub.apply_translation((0, 0.5, 0.25))
    return body, nub


def nub_center(path):
    """where the nub (the smaller mesh) ends up"""
    stage = Usd.Stage.Open(path)
    cache = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render])
    boxes = []
    for prim in stage.Traverse():
        if prim.IsA(UsdGeom.Mesh):
            box = cache.ComputeWorldBound(prim).ComputeAlignedRange()
            boxes.append((box.GetSize()[0] * box.GetSize()[1] * box.GetSize()[2], np.array(box.GetMidpoint())))
    return min(boxes, key=lambda each: each[0])[1]


def test_gltf(work):
    body, nub = tall_in_y_with_front_nub()
    scene = trimesh.Scene()
    scene.add_geometry(body, node_name="body", geom_name="body")
    scene.add_geometry(nub, node_name="nub", geom_name="nub")
    glb = os.path.join(work, "tall.glb")
    scene.export(glb)
    out = os.path.join(work, "gltf.usda")
    convert(glb, out)
    assert_size(out, [0.2, 0.5, 1.0], "glb")  # body 0.4 deep plus the nub poking 0.1 out the front
    # +90 deg about X: glTF's front (+Z) is -Y, handedness kept
    assert nub_center(out)[1] < -0.2, f"glb: front nub at {nub_center(out)}, expected on -Y"
    # --front +z turns glTF's front to +X
    out = os.path.join(work, "gltf_front.usda")
    convert(glb, out, "--front", "+z")
    assert nub_center(out)[0] > 0.2, f"glb --front +z: nub at {nub_center(out)}, expected on +X"
    # --up z: the file is taken as already Z up (so it stays tall in Y)
    out = os.path.join(work, "gltf_up_z.usda")
    convert(glb, out, "--up", "z")
    lo, hi = bounds(out)
    assert (hi - lo)[1] > 0.99, "--up z still turned the model"
    # --unit cm: a file in centimeters
    out = os.path.join(work, "gltf_cm.usda")
    convert(glb, out, "--unit", "cm")
    lo, hi = bounds(out)
    assert abs((hi - lo)[2] - 0.01) < 1e-4, f"--unit cm: height {(hi - lo)[2]}"


def test_obj(work):
    body, _ = tall_in_y_with_front_nub()
    obj = os.path.join(work, "tall.obj")
    body.export(obj)
    out = os.path.join(work, "obj.usda")
    convert(obj, out)
    assert_size(out, [0.2, 0.4, 1.0], "obj")


def test_usd_y_up_centimeters(work):
    """a Y-up stage in centimeters whose material sits in a root /Looks beside the default prim"""
    source = os.path.join(work, "y_up_cm.usda")
    stage = Usd.Stage.CreateNew(source)
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 0.01)
    model = UsdGeom.Xform.Define(stage, "/model")
    stage.SetDefaultPrim(model.GetPrim())
    body = trimesh.creation.box(extents=(20, 100, 40))
    body.apply_translation((0, 50, 0))
    mesh = UsdGeom.Mesh.Define(stage, "/model/body")
    mesh.CreatePointsAttr([Gf.Vec3f(*map(float, p)) for p in body.vertices])
    mesh.CreateFaceVertexCountsAttr([3] * len(body.faces))
    mesh.CreateFaceVertexIndicesAttr([int(i) for i in body.faces.reshape(-1)])
    material = UsdShade.Material.Define(stage, "/Looks/red")
    shader = UsdShade.Shader.Define(stage, "/Looks/red/surface")
    shader.CreateIdAttr("UsdPreviewSurface")
    shader.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(1, 0, 0))
    material.CreateSurfaceOutput().ConnectToSource(shader.ConnectableAPI(), "surface")
    UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(material)
    stage.GetRootLayer().Save()

    out = os.path.join(work, "usd.usda")
    convert(source, out)
    assert_size(out, [0.2, 0.4, 1.0], "usd (Y up, cm)")
    assert_bindings_survive_reference(out, "usd")


def assert_bindings_survive_reference(path, label):
    """a scene referencing the file by its default prim, with its own pose on the reference, still has every material"""
    scene = Usd.Stage.CreateInMemory()
    UsdGeom.SetStageUpAxis(scene, UsdGeom.Tokens.z)
    placed = UsdGeom.Xform.Define(scene, "/World/placed")
    placed.GetPrim().GetReferences().AddReference(path)
    # the scene's own pose replaces the reference's op stack: the up/unit correction must not live there
    placed.ClearXformOpOrder()
    placed.AddTranslateOp().Set(Gf.Vec3d(10, 0, 0))
    meshes = [prim for prim in Usd.PrimRange(placed.GetPrim()) if prim.IsA(UsdGeom.Mesh) and UsdGeom.Imageable(prim).ComputePurpose() != UsdGeom.Tokens.guide]
    assert meshes, f"{label}: the reference brought no meshes"
    for prim in meshes:
        bound, _ = UsdShade.MaterialBindingAPI(prim).ComputeBoundMaterial()
        assert bound and bound.GetPrim().IsValid(), f"{label}: {prim.GetPath()} lost its material through the reference"
    box = UsdGeom.BBoxCache(Usd.TimeCode.Default(), [UsdGeom.Tokens.default_, UsdGeom.Tokens.render]).ComputeWorldBound(placed.GetPrim()).ComputeAlignedRange()
    lo, hi = bounds(path)
    assert np.allclose(np.array(box.GetSize()), hi - lo, atol=1e-3), f"{label}: the correction was lost when the scene posed the reference"


def test_materials_and_textures(work):
    """three meshes share one textured JPEG material, one has a plain one: two Materials, one texture file, its bytes as shipped"""
    buffer = io.BytesIO()
    Image.fromarray((np.random.default_rng(0).random((16, 16, 3)) * 255).astype(np.uint8)).save(buffer, "JPEG")
    jpeg = buffer.getvalue()
    paint = trimesh.visual.material.PBRMaterial(name="car paint", baseColorTexture=Image.open(io.BytesIO(jpeg)))
    glass = trimesh.visual.material.PBRMaterial(name="glass", baseColorFactor=[200, 220, 255, 100])
    scene = trimesh.Scene()
    for index in range(3):
        part = trimesh.creation.box(extents=(0.3, 0.3, 0.3))
        part.apply_translation((index, 0.15, 0))
        part.visual = trimesh.visual.TextureVisuals(uv=np.random.default_rng(index).random((len(part.vertices), 2)), material=paint)
        scene.add_geometry(part, node_name=f"panel_{index}", geom_name=f"panel_{index}")
    window = trimesh.creation.box(extents=(0.3, 0.3, 0.3))
    window.visual = trimesh.visual.TextureVisuals(material=glass)
    scene.add_geometry(window, node_name="window", geom_name="window")
    glb = os.path.join(work, "materials.glb")
    scene.export(glb)
    out = os.path.join(work, "materials", "model.usda")
    os.makedirs(os.path.dirname(out))
    convert(glb, out, "--root", "model")
    stage = Usd.Stage.Open(out)
    materials = [prim for prim in stage.Traverse() if prim.IsA(UsdShade.Material)]
    names = sorted(prim.GetName() for prim in materials)
    assert names == ["car_paint", "glass"], f"materials {names}, expected one per source material"
    assert all(str(prim.GetPath()).startswith("/model/Looks/") for prim in materials), "materials are not under the default prim"
    textures = os.listdir(os.path.join(work, "materials", "model_textures"))
    assert len(textures) == 1 and textures[0].endswith(".jpg"), f"textures {textures}, expected one .jpg"
    written = open(os.path.join(work, "materials", "model_textures", textures[0]), "rb").read()
    assert Image.open(io.BytesIO(written)).format == "JPEG" and written in open(glb, "rb").read(), "texture re-encoded, not the bytes the glb ships"
    assert_bindings_survive_reference(out, "materials")


def test_default_and_texture_only_materials(work):
    """a material with no factors at all (glTF default: white, metallic 1, roughness 1) and one with only a texture are
    both written, named as in the glTF, and every mesh is bound, with or without texture coordinates"""
    buffer = io.BytesIO()
    Image.fromarray(np.full((8, 8, 3), 90, np.uint8)).save(buffer, "PNG")
    plain = trimesh.visual.material.PBRMaterial(name="Body")
    textured = trimesh.visual.material.PBRMaterial(name="Decal", baseColorTexture=Image.open(io.BytesIO(buffer.getvalue())))
    scene = trimesh.Scene()
    for index, (material, with_uv) in enumerate([(plain, False), (plain, True), (textured, True), (textured, False)]):
        part = trimesh.creation.box(extents=(0.3, 0.3, 0.3))
        part.apply_translation((index, 0.15, 0))
        uv = np.random.default_rng(index).random((len(part.vertices), 2)) if with_uv else None
        part.visual = trimesh.visual.TextureVisuals(uv=uv, material=material)
        scene.add_geometry(part, node_name=f"part_{index}", geom_name=f"part_{index}")
    glb = os.path.join(work, "defaults.glb")
    scene.export(glb)
    out = os.path.join(work, "defaults.usda")
    convert(glb, out, "--root", "model")
    stage = Usd.Stage.Open(out)
    materials = {prim.GetName(): prim for prim in stage.Traverse() if prim.IsA(UsdShade.Material)}
    assert sorted(materials) == ["Body", "Decal"], f"materials {sorted(materials)}, expected Body and Decal"
    surface = UsdShade.Shader(materials["Body"].GetChild("PreviewSurface"))
    assert tuple(surface.GetInput("diffuseColor").Get()) == (1, 1, 1), "default base color is not white"
    assert surface.GetInput("metallic").Get() == 1 and surface.GetInput("roughness").Get() == 1, "glTF default metallic/roughness are 1"
    meshes = [prim for prim in stage.Traverse() if prim.IsA(UsdGeom.Mesh)]
    unbound = [str(p.GetPath()) for p in meshes if not UsdShade.MaterialBindingAPI(p).ComputeBoundMaterial()[0]]
    assert len(meshes) == 4 and not unbound, f"unbound meshes {unbound}"


def test_real_library_cars(work):
    """downloaded cars keep their material/texture counts and every mesh bound (car_sedan_2: 88 meshes, 16 materials,
    textures incl. metallic-roughness and normal maps read as such; car_suv and car_hatch: body paint with glTF default factors); skipped where not cached"""
    notes = []
    for name in ("car_sedan_2", "car_suv", "car_hatch"):
        glb = os.path.expanduser(f"~/.cache/recording2sim/assets/{name}/model.glb")
        if not os.path.exists(glb):
            notes.append(f"{name} skipped (not cached)")
            continue
        check_car(glb, os.path.join(work, name))
    return "; ".join(notes)


def check_car(glb, work):
    scene = trimesh.load(glb, force="scene", process=False)
    source_materials = {id(m.visual.material): m.visual.material for m in scene.geometry.values() if getattr(m.visual, "material", None) is not None}
    source_images = {id(m.baseColorTexture) for m in source_materials.values() if getattr(m, "baseColorTexture", None) is not None}
    out = os.path.join(work, "car", "model.usda")
    os.makedirs(os.path.dirname(out))
    convert(glb, out, "--root", "model")
    stage = Usd.Stage.Open(out)
    materials = [prim for prim in stage.Traverse() if prim.IsA(UsdShade.Material)]
    assert len(materials) == len(source_materials), f"car: {len(materials)} materials for {len(source_materials)} source materials"
    meshes = [prim for prim in stage.Traverse() if prim.IsA(UsdGeom.Mesh)]
    assert all(UsdShade.MaterialBindingAPI(p).ComputeBoundMaterial()[0] for p in meshes), "car: a mesh is unbound"
    assert {p.GetCustomDataByKey("sourceName") for p in materials} == {m.name for m in source_materials.values()}, "car: material names changed"
    texture_dir = os.path.join(work, "car", "model_textures")
    textures = os.listdir(texture_dir) if os.path.isdir(texture_dir) else []
    source_images |= {id(getattr(m, k)) for m in source_materials.values() for k in ("metallicRoughnessTexture", "normalTexture") if getattr(m, k, None) is not None}
    assert len(textures) == len(source_images), f"car: {len(textures)} texture files for {len(source_images)} source images"
    # a metallicRoughnessTexture drives metallic (B) and roughness (G); the factor alone (glTF default 1) would make chrome
    for material in source_materials.values():
        if getattr(material, "metallicRoughnessTexture", None) is None:
            continue
        prim = next(p for p in materials if p.GetCustomDataByKey("sourceName") == material.name)
        surface = UsdShade.Shader(prim.GetChild("PreviewSurface"))
        for name, channel in (("metallic", "b"), ("roughness", "g")):
            source, output, _ = surface.GetInput(name).GetConnectedSource()
            assert source and output == channel, f"car: {material.name} {name} is not read from the texture's {channel}"
    lo, hi = bounds(out)
    size = hi - lo
    assert size[0] > size[1] > size[2], f"car: size {np.round(size, 2)} is not long in X, wide in Y, low in Z"
    assert_bindings_survive_reference(out, "car")


def normals_against_winding(path):
    """(triangles whose vertex normals all point against the face, triangles, transforms that mirror), in world
    space, with USD's rule that a mirroring transform flips the winding"""
    stage = Usd.Stage.Open(path)
    cache = UsdGeom.XformCache()
    bad = total = mirrors = 0
    for prim in stage.Traverse():
        if prim.IsA(UsdGeom.Xformable) and np.linalg.det(np.array(UsdGeom.Xformable(prim).GetLocalTransformation())[:3, :3]) < 0:
            mirrors += 1
        if not prim.IsA(UsdGeom.Mesh) or UsdGeom.Imageable(prim).ComputePurpose() == UsdGeom.Tokens.guide:
            continue
        mesh = UsdGeom.Mesh(prim)
        normals = mesh.GetNormalsAttr().Get()
        if normals is None:
            continue
        matrix = np.array(cache.GetLocalToWorldTransform(prim)).T[:3, :3]
        points = np.array(mesh.GetPointsAttr().Get()) @ matrix.T
        faces = np.array(mesh.GetFaceVertexIndicesAttr().Get()).reshape(-1, 3)
        world_normals = np.array(normals) @ np.linalg.inv(matrix)  # n' = M^-T n, as rows
        face_normals = np.cross(points[faces[:, 1]] - points[faces[:, 0]], points[faces[:, 2]] - points[faces[:, 0]])
        if np.linalg.det(matrix) < 0:
            face_normals = -face_normals
        bad += int((np.einsum("fcj,fj->fc", world_normals[faces], face_normals) < 0).all(axis=1).sum())
        total += len(faces)
    return bad, total, mirrors


def outward_box(extents, at):
    box = trimesh.creation.box(extents=extents)
    box.apply_translation(at)
    box.vertex_normals  # computed from the outward winding, then carried as authored normals
    return box


def test_mirrored_nodes_and_inverted_winding(work):
    """a part under a mirroring node (a car's other side) and a part whose winding is inside out against its normals
    both come out with every triangle facing the way its normals do, and no transform that mirrors"""
    scene = trimesh.Scene()
    scene.add_geometry(outward_box((0.4, 0.2, 0.3), (0.5, 0.15, 0)), node_name="left", geom_name="left")
    mirror = np.diag([1.0, 1.0, -1.0, 1.0])
    scene.add_geometry(outward_box((0.4, 0.2, 0.3), (0.5, 0.15, 0.5)), node_name="right", geom_name="right", transform=mirror)
    inside_out = outward_box((0.2, 0.2, 0.2), (-0.5, 0.1, 0))
    normals = inside_out.vertex_normals.copy()
    inside_out = trimesh.Trimesh(inside_out.vertices, inside_out.faces[:, ::-1], vertex_normals=normals, process=False)
    scene.add_geometry(inside_out, node_name="inside_out", geom_name="inside_out")
    glb = os.path.join(work, "mirrored.glb")
    scene.export(glb)
    out = os.path.join(work, "mirrored.usda")
    convert(glb, out)
    bad, total, mirrors = normals_against_winding(out)
    assert mirrors == 0, f"{mirrors} transforms still mirror"
    assert bad == 0, f"{bad} of {total} triangles face against their normals"
    lo, hi = bounds(out)
    assert np.allclose(hi - lo, [1.3, 0.8, 0.25], atol=1e-3), f"mirrored part moved: size {np.round(hi - lo, 3)}"
    # --keep-winding leaves the inside-out part as it came
    out = os.path.join(work, "kept.usda")
    convert(glb, out, "--keep-winding")
    bad, total, _ = normals_against_winding(out)
    assert bad == 12, f"--keep-winding: {bad} triangles against their normals, expected the inside-out box's 12"


def test_real_car_normals(work):
    """car_pickup ships 41k of 149k triangles wound against their own normals: none are left"""
    glb = os.path.expanduser("~/.cache/recording2sim/assets/car_pickup/model.glb")
    if not os.path.exists(glb):
        return "skipped (no car_pickup in the cache)"
    out = os.path.join(work, "pickup.usda")
    convert(glb, out, "--root", "model")
    bad, total, mirrors = normals_against_winding(out)
    assert bad == 0 and mirrors == 0, f"car_pickup: {bad} of {total} triangles against their normals, {mirrors} mirroring transforms"


def test_fbx(work):
    """Blender-made FBX files of a 0.2 x 0.4 x 1.0 box (Blender's X, Y, Z): Y up and Z up in centimeters, Y up in meters"""
    for name in ("tall_y_up.fbx", "tall_z_up.fbx", "tall_meters.fbx"):
        out = os.path.join(work, name.replace(".fbx", ".usda"))
        convert(os.path.join(FIXTURES, name), out)
        lo, hi = bounds(out)
        size = hi - lo
        assert abs(size[2] - 1.0) < 1e-3 and abs(lo[2]) < 1e-3, f"{name}: size {np.round(size, 3)}, bottom {lo[2]:.3f}: not 1 m tall standing on z=0"
        assert np.allclose(sorted(size[:2]), [0.2, 0.4], atol=1e-3), f"{name}: footprint {np.round(size[:2], 3)}"
    # a file whose settings lie: --up names its real up axis (here: says Z, and Z it is, so --up z changes nothing)
    out = os.path.join(work, "z_up_override.usda")
    convert(os.path.join(FIXTURES, "tall_z_up.fbx"), out, "--up", "z")
    lo, hi = bounds(out)
    assert abs((hi - lo)[2] - 1.0) < 1e-3, f"tall_z_up.fbx --up z: size {np.round(hi - lo, 3)}"


RENDER_PREVIEW = shlex.split(os.environ.get("RENDER_PREVIEW") or f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(HERE, '..', 'python', 'render_preview.py'))}")
CONTACT_SHEET = shlex.split(os.environ.get("CONTACT_SHEET") or f"{shlex.quote(sys.executable)} {shlex.quote(os.path.join(HERE, '..', 'python', 'contact_sheet.py'))}")


def have_blender():
    import shutil
    return any(p and os.path.exists(p) for p in (os.environ.get("BLENDER"), "/Applications/Blender.app/Contents/MacOS/Blender", shutil.which("blender")))


def render(source, out, *flags):
    result = subprocess.run([*RENDER_PREVIEW, source, "-o", out, "--size", "96", "--samples", "4", *flags], capture_output=True, text=True)
    assert result.returncode == 0, f"render-preview {source} failed:\n{result.stdout}\n{result.stderr}"
    return json.load(open(os.path.splitext(out)[0] + ".json"))


def test_render_preview(work):
    """a tall-in-Y glb renders standing up; a variant picks the geometry; a primvar recolors through the USD's own
    UsdPrimvarReader (red only when set, the reader's grey fallback otherwise); contact-sheet tiles them"""
    if not have_blender():
        return "skipped (no Blender: set BLENDER)"
    body, _ = tall_in_y_with_front_nub()
    glb = os.path.join(work, "tall.glb")
    body.export(glb)
    info = render(glb, os.path.join(work, "tall.png"), "--views", "3q,top")
    assert np.allclose(info["size_m"], [0.2, 0.4, 1.0], atol=1e-3), f"tall glb rendered with size {info['size_m']}"
    assert Image.open(os.path.join(work, "tall.png")).size == (192, 96), "two 96 px views side by side"

    # a model with a lod variant set (big/small box) and its paint from primvar body_color (fallback grey)
    source = os.path.join(work, "painted.usda")
    stage = Usd.Stage.CreateNew(source)
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    model = UsdGeom.Xform.Define(stage, "/model")
    stage.SetDefaultPrim(model.GetPrim())
    material = UsdShade.Material.Define(stage, "/model/Looks/paint")
    surface = UsdShade.Shader.Define(stage, "/model/Looks/paint/surface")
    surface.CreateIdAttr("UsdPreviewSurface")
    reader = UsdShade.Shader.Define(stage, "/model/Looks/paint/body_color")
    reader.CreateIdAttr("UsdPrimvarReader_float3")
    reader.CreateInput("varname", Sdf.ValueTypeNames.String).Set("body_color")
    reader.CreateInput("fallback", Sdf.ValueTypeNames.Float3).Set(Gf.Vec3f(0.5, 0.5, 0.5))
    surface.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).ConnectToSource(reader.CreateOutput("result", Sdf.ValueTypeNames.Float3))
    material.CreateSurfaceOutput().ConnectToSource(surface.ConnectableAPI(), "surface")
    lod = model.GetPrim().GetVariantSets().AddVariantSet("lod")
    for name, extent in (("big", 2.0), ("small", 1.0)):
        lod.AddVariant(name)
        lod.SetVariantSelection(name)
        with lod.GetVariantEditContext():
            box = trimesh.creation.box(extents=(extent, extent, extent))
            box.apply_translation((0, 0, extent / 2))
            mesh = UsdGeom.Mesh.Define(stage, "/model/box")
            mesh.CreatePointsAttr([Gf.Vec3f(*map(float, p)) for p in box.vertices])
            mesh.CreateFaceVertexCountsAttr([3] * len(box.faces))
            mesh.CreateFaceVertexIndicesAttr([int(i) for i in box.faces.reshape(-1)])
            UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(material)
    lod.SetVariantSelection("big")
    stage.GetRootLayer().Save()

    def redness(path):
        pixels = np.asarray(Image.open(path).convert("RGB"), float)
        middle = pixels[30:66, 30:66]
        return float((middle[..., 0] - middle[..., 1]).mean())

    info = render(source, os.path.join(work, "small.png"), "--variant", "lod=small", "--no-marker")
    assert np.allclose(info["size_m"], [1, 1, 1], atol=1e-3), f"--variant lod=small rendered size {info['size_m']}"
    plain = redness(os.path.join(work, "small.png"))
    render(source, os.path.join(work, "red.png"), "--variant", "lod=small", "--primvar", "body_color=0.9,0.05,0.05", "--no-marker")
    red = redness(os.path.join(work, "red.png"))
    assert plain < 10 and red > 60, f"primvar recolor: red-green {plain:.0f} without, {red:.0f} with body_color red"
    middle = np.asarray(Image.open(os.path.join(work, "small.png")).convert("RGB"), float)[30:66, 30:66]
    assert middle.mean() > 60, f"without --primvar the body is dark ({middle.mean():.0f}): the reader's grey fallback was not used"

    # a lod variant referencing another asset's model: the caption credits that asset's meta.json, not the model's
    for folder, author in (("main", "main author"), ("shared_low", "low author")):
        os.makedirs(os.path.join(work, folder))
        json.dump({"license": "CC0", "author": author}, open(os.path.join(work, folder, "meta.json"), "w"))
    low_model = os.path.join(work, "shared_low", "model.usda")
    shutil.copy(source, low_model)
    main = os.path.join(work, "main", "model.usda")
    stage = Usd.Stage.CreateNew(main)
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)
    model = UsdGeom.Xform.Define(stage, "/model")
    stage.SetDefaultPrim(model.GetPrim())
    lod = model.GetPrim().GetVariantSets().AddVariantSet("lod")
    lod.AddVariant("high")
    lod.AddVariant("low")
    # as the library does: each variant references its model on a child prim
    for name, reference in (("high", "../painted.usda"), ("low", "../shared_low/model.usda")):
        lod.SetVariantSelection(name)
        with lod.GetVariantEditContext():
            stage.DefinePrim(f"/model/{name}", "Xform").GetReferences().AddReference(reference)
    lod.SetVariantSelection("high")
    stage.GetRootLayer().Save()
    info = render(main, os.path.join(work, "credit_low.png"), "--variant", "lod=low")
    assert info.get("author") == "low author", f"lod=low credited {info.get('author')}, not the referenced asset's author"
    info = render(main, os.path.join(work, "credit_high.png"), "--variant", "lod=high")
    assert info.get("author") == "main author", f"lod=high credited {info.get('author')}, not the model's own author"

    out = os.path.join(work, "sheet.jpg")
    result = subprocess.run([*CONTACT_SHEET, "-o", out, "--row", "renders", os.path.join(work, "small.png"), os.path.join(work, "red.png"), "--row", os.path.join(work, "tall.png") + "::tall"], capture_output=True, text=True)
    assert result.returncode == 0 and os.path.exists(out), f"contact-sheet failed: {result.stderr}"


def test_alpha_mask_and_blend(work):
    """glTF alphaMode MASK: opacity from the base color texture's alpha and opacityThreshold = alphaCutoff (leaf cards
    are cut out, not drawn as squares); BLEND: opacity from the alpha, no threshold; OPAQUE with an RGBA texture: no
    opacity (its alpha is ignored)"""
    rgba = np.zeros((8, 8, 4), np.uint8)
    rgba[..., 1] = 160
    rgba[2:6, 2:6, 3] = 255  # a leaf in the middle of a transparent card
    def png():
        buffer = io.BytesIO()
        Image.fromarray(rgba, "RGBA").save(buffer, "PNG")
        return Image.open(io.BytesIO(buffer.getvalue()))
    cases = {"leaf": ("MASK", 0.4), "film": ("BLEND", None), "card": ("OPAQUE", None)}
    scene = trimesh.Scene()
    for index, (name, (mode, cutoff)) in enumerate(cases.items()):
        quad = trimesh.Trimesh([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], [[0, 1, 2], [0, 2, 3]], process=False)
        quad.apply_translation((index * 1.5, 0, 0))
        kwargs = {"alphaCutoff": cutoff} if cutoff is not None else {}
        material = trimesh.visual.material.PBRMaterial(name=name, baseColorTexture=png(), alphaMode=mode, **kwargs)
        quad.visual = trimesh.visual.TextureVisuals(uv=[[0, 0], [1, 0], [1, 1], [0, 1]], material=material)
        scene.add_geometry(quad, node_name=name, geom_name=name)
    glb = os.path.join(work, "alpha.glb")
    scene.export(glb)
    out = os.path.join(work, "alpha", "model.usda")
    os.makedirs(os.path.dirname(out))
    convert(glb, out, "--root", "model")
    stage = Usd.Stage.Open(out)
    surface = lambda name: UsdShade.Shader(stage.GetPrimAtPath(f"/model/Looks/{name}/PreviewSurface"))
    leaf = surface("leaf")
    source = leaf.GetInput("opacity").GetConnectedSources()[0][0]
    assert source.sourceName == "a" and UsdShade.Shader(source.source.GetPrim()).GetIdAttr().Get() == "UsdUVTexture", "MASK opacity is not the texture's alpha"
    assert abs(leaf.GetInput("opacityThreshold").Get() - 0.4) < 1e-6, "MASK opacityThreshold is not alphaCutoff"
    film = surface("film")
    assert film.GetInput("opacity").HasConnectedSource() and not film.GetInput("opacityThreshold"), "BLEND: opacity from alpha, no threshold"
    card = surface("card")
    assert not card.GetInput("opacity"), "OPAQUE ignores the texture's alpha"


def test_names_unique_after_sanitizing(work):
    """Node, mesh and material names that differ only in characters USD can't hold ("stuplp_01 - Default_0",
    "stuplp_01_-_Default_0") become distinct prims (a _1 suffix), never one path written twice; a mesh named like its
    node stays below it"""
    scene = trimesh.Scene()
    for index, name in enumerate(["stuplp_01 - Default_0", "stuplp_01_-_Default_0", "stuplp_01___Default_0"]):
        box = trimesh.creation.box((0.2, 0.2, 1.0))
        box.apply_translation((index, 0, 0))
        box.visual = trimesh.visual.TextureVisuals(material=trimesh.visual.material.PBRMaterial(name=name.replace("stuplp", "mat")))
        scene.add_geometry(box, node_name=name, geom_name=name)
    glb = os.path.join(work, "names.glb")
    scene.export(glb)
    out = os.path.join(work, "names", "model.usda")
    os.makedirs(os.path.dirname(out))
    convert(glb, out, "--root", "model")
    stage = Usd.Stage.Open(out)
    meshes = [str(p.GetPath()) for p in stage.Traverse() if p.IsA(UsdGeom.Mesh)]
    assert len(meshes) == 3 and len(set(meshes)) == 3, f"names collided after sanitizing: {meshes}"
    looks = [p.GetName() for p in stage.GetPrimAtPath("/model/Looks").GetChildren()]
    assert len(looks) == len(set(looks)) == 3, f"material names collided: {looks}"
    for prim in stage.Traverse():
        names = [c.GetName() for c in prim.GetChildren()]
        assert len(names) == len(set(names)), f"{prim.GetPath()} lists a child twice: {names}"


def main():
    failures = 0
    with tempfile.TemporaryDirectory(prefix="mesh_to_usd_test_") as work:
        for name, test in [(k, v) for k, v in globals().items() if k.startswith("test_") and callable(v)]:
            case = os.path.join(work, name)
            os.makedirs(case)
            try:
                note = test(case)
                print(f"ok    {name}{' ' + note if note else ''}")
            except Exception as error:
                failures += 1
                print(f"FAIL  {name}: {type(error).__name__ + ': ' if not isinstance(error, AssertionError) else ''}{error}")
    print(f"{failures} failed" if failures else "all passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
