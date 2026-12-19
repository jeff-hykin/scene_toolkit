"""Blender side of render-preview: blender -b --factory-startup --python blender_preview.py -- job.json
job: {"glb", "views": ["3q", ...], "size": [w, h], "samples", "marker", "prefix"} -> <prefix>_<view>.png
The glb's meshes are already evaluated (colors, textures); this only frames, lights and renders them."""

import json
import math
import sys

import bpy
from mathutils import Vector

job = json.load(open(sys.argv[sys.argv.index("--") + 1]))
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
engines = [item.identifier for item in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items]
for engine in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE", "CYCLES"):
    if engine in engines:
        scene.render.engine = engine
        break
if scene.render.engine == "CYCLES":
    scene.cycles.samples = job["samples"]
    scene.cycles.device = "CPU"
else:
    scene.eevee.taa_render_samples = job["samples"]
scene.render.resolution_x, scene.render.resolution_y = job["size"]
scene.render.resolution_percentage = 100
try:
    scene.view_settings.view_transform = "Standard"  # colors as authored, not AgX's
except TypeError:
    pass

bpy.ops.import_scene.gltf(filepath=job["glb"])
meshes = [o for o in scene.objects if o.type == "MESH"]
bpy.context.view_layer.update()
lo = Vector((1e9, 1e9, 1e9))
hi = Vector((-1e9, -1e9, -1e9))
for o in meshes:
    for corner in o.bound_box:
        world = o.matrix_world @ Vector(corner)
        lo = Vector(map(min, lo, world))
        hi = Vector(map(max, hi, world))
center = (lo + hi) / 2
radius = max((hi - lo).length / 2, 1e-3)

# neutral world, a soft key light
world = bpy.data.worlds.new("world")
scene.world = world
world.use_nodes = True
background = next(n for n in world.node_tree.nodes if n.type == "BACKGROUND")
background.inputs[0].default_value = (0.62, 0.65, 0.7, 1)
background.inputs[1].default_value = 0.45
sun = bpy.data.objects.new("key", bpy.data.lights.new("key", "SUN"))
sun.data.energy = 2.2
sun.data.angle = math.radians(15)  # soft shadows
sun.rotation_euler = (math.radians(45), 0, math.radians(35))
scene.collection.objects.link(sun)


def material(name, rgb):
    made = bpy.data.materials.new(name)
    made.use_nodes = True
    shader = next(n for n in made.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
    shader.inputs["Base Color"].default_value = (*rgb, 1)
    shader.inputs["Roughness"].default_value = 0.9
    return made, shader


# checker floor in 0.5 m squares (1 m once the model is over 20 m)
bpy.ops.mesh.primitive_plane_add(size=max(40 * radius, 20), location=(center.x, center.y, lo.z))
floor = bpy.context.active_object
floor_material, floor_shader = material("floor", (0.5, 0.5, 0.5))
nodes, links = floor_material.node_tree.nodes, floor_material.node_tree.links
checker = nodes.new("ShaderNodeTexChecker")
checker.inputs["Color1"].default_value = (0.42, 0.42, 0.42, 1)
checker.inputs["Color2"].default_value = (0.55, 0.55, 0.55, 1)
checker.inputs["Scale"].default_value = 1.0 if radius > 10 else 2.0
coordinates = nodes.new("ShaderNodeTexCoord")
links.new(coordinates.outputs["Object"], checker.inputs["Vector"])
links.new(checker.outputs["Color"], floor_shader.inputs["Base Color"])
floor.data.materials.append(floor_material)

# the front: a small red arrow on the floor past the model's +X end, pointing +X
if job["marker"]:
    length = max(0.12 * radius, 0.05)
    bpy.ops.mesh.primitive_cone_add(vertices=3, radius1=length * 0.45, depth=length, location=(hi.x + length * 0.8, center.y, lo.z + 0.01))
    arrow = bpy.context.active_object
    arrow.rotation_euler = (0, math.radians(90), 0)
    arrow.scale = (0.15, 1, 1)
    arrow.data.materials.append(material("marker", (0.85, 0.08, 0.05))[0])

camera = bpy.data.objects.new("camera", bpy.data.cameras.new("camera"))
scene.collection.objects.link(camera)
scene.camera = camera
camera.data.lens = 50
camera.data.sensor_width = 36
camera.data.sensor_fit = "AUTO"
width, height = job["size"]
half_wide = math.atan(18 / 50)
half_other = math.atan(math.tan(half_wide) * min(width, height) / max(width, height))
distance = radius / math.sin(half_other) * 1.05
camera.data.clip_end = distance * 10 + 100
directions = {
    "3q": Vector((1.0, -0.85, 0.6)),  # from the front-left, above
    "side": Vector((0.0, -1.0, 0.12)),  # from -Y: front to the right
    "top": Vector((0.0, 0.0, 1.0)),  # +X to the right
    "front": Vector((1.0, 0.0, 0.12)),  # from +X, looking at the front
}
for view in job["views"]:
    direction = directions[view].normalized()
    camera.location = center + direction * distance
    # looking straight down: +X to the right, +Y up in the image
    camera.rotation_euler = (0, 0, 0) if view == "top" else (-direction).to_track_quat("-Z", "Y").to_euler()
    scene.render.filepath = f"{job['prefix']}_{view}.png"
    bpy.ops.render.render(write_still=True)
