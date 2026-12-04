"""The Rust/Python contract: a scene document in, a correct USD stage out.

`tests/fixtures/tiny_scene.json` is a hand-written miniature of what the
generator emits -- nested structural prims, a `Scope` override, transforms at
several depths, and both kinds of part. It is deliberately *not* generated from
the Rust side: it pins the document format independently, so a change to either
end that breaks the agreement fails here rather than downstream in Isaac.

Everything asserted below is something that fails silently in a renderer if the
builder stops doing it -- see `misina_lab/usd/build.py`'s module docstring.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import pathlib
from collections.abc import Callable

import pytest
from pxr import Gf, Sdf, Usd, UsdGeom, UsdPhysics, UsdShade, UsdSkel, Vt

import misina_lab.usd
from misina_lab.usd import GEOM, build_stage
from misina_lab.usd.build import (
    ALONG,
    ANIMATION,
    CABLE_MATERIAL,
    COLOR_TEXTURE,
    MATERIAL,
    MDL_OPAQUE,
    MDL_TRANSLUCENT,
    NORMAL_TEXTURE,
    SHADER,
    SKELETON,
    ST_READER,
    TEXTURES,
    skin_weights,
)

ROOT = "/Vineyard"
"""The fixture document's root: the stage's default prim is named after it."""
PARTS = f"{ROOT}/{misina_lab.usd.PARTS}"

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "tiny_scene.json"

VINE = f"{ROOT}/Planting/Row_00/Vine_000"
LEAF = f"{VINE}/Shoot_00/Leaf_00"
CABLE = f"{VINE}/Shoot_01/Cable"
SKIN = f"{VINE}/Shoot_01/Skin"
TERRAIN = f"{ROOT}/Terrain"


def applied_schemas(prim: Usd.Prim) -> list[str]:
    """Every applied API schema, including the ones USD does not know.

    The deformable-curve schemas are codeless and ship with the solver rather
    than with USD, so `Usd.Prim.GetAppliedSchemas` filters them out of its
    answer. This is the query Isaac Lab and Newton make."""
    return list(prim.GetPrimTypeInfo().GetAppliedAPISchemas())


def part_mesh(stage: Usd.Stage, name: str) -> UsdGeom.Mesh:
    """The `Mesh` inside a part. A part is an Xform wrapping it, so that
    instancing a reference to the part shares the geometry."""
    return UsdGeom.Mesh(stage.GetPrimAtPath(f"{PARTS}/{name}/{GEOM}"))


@pytest.fixture(scope="module")
def doc() -> dict:
    return json.loads(FIXTURE.read_text())


@pytest.fixture
def stage(doc: dict, tmp_path: pathlib.Path) -> Usd.Stage:
    return build_stage(doc, str(tmp_path / "scene.usda"))


# --- stage metadata -------------------------------------------------


def test_stage_declares_the_documents_coordinate_convention(stage: Usd.Stage):
    """Root-layer-only metadata: a consumer cannot correct for a wrong one,
    and USD defaults to Y-up when it is unauthored."""
    assert UsdGeom.GetStageUpAxis(stage) == UsdGeom.Tokens.z
    assert UsdGeom.GetStageMetersPerUnit(stage) == 1.0


def test_the_scene_root_is_the_default_prim(stage: Usd.Stage):
    """So a consumer referencing the layer gets the whole asset."""
    default = stage.GetDefaultPrim()
    assert default.GetPath() == ROOT
    assert default.GetTypeName() == "Xform"


def test_the_parts_library_is_an_abstract_class_inside_the_root(stage: Usd.Stage):
    """`class` so a renderer doesn't draw the library as a pile at the origin;
    inside the root so relationship targets can be namespace-mapped later."""
    library = stage.GetPrimAtPath(PARTS)
    assert library.IsAbstract()
    assert library.GetTypeName() == "Scope"
    assert PARTS.startswith(f"{ROOT}/")


# --- the parts ------------------------------------------------------


def test_a_part_wraps_its_mesh_in_an_xform(stage: Usd.Stage):
    """The whole reason `instanceable` buys anything. An instance shares its
    *descendants* through a prototype while its own attributes stay on the
    instance, so a bare Mesh would share nothing at all."""
    assert stage.GetPrimAtPath(f"{PARTS}/Leaf_1").GetTypeName() == "Xform"
    assert part_mesh(stage, "Leaf_1").GetPrim().GetTypeName() == "Mesh"


def test_a_part_is_a_polygon_mesh_and_not_a_subdivision_cage(stage: Usd.Stage):
    """USD's default is catmullClark, which rounds the teeth off a leaf."""
    assert part_mesh(stage, "Leaf_1").GetSubdivisionSchemeAttr().Get() == UsdGeom.Tokens.none


def test_a_parts_faces_are_triangles_reconstructed_from_the_index_count(
    stage: Usd.Stage,
):
    mesh = part_mesh(stage, "Leaf_1")
    assert list(mesh.GetFaceVertexIndicesAttr().Get()) == [0, 1, 2]
    assert list(mesh.GetFaceVertexCountsAttr().Get()) == [3]
    assert len(mesh.GetPointsAttr().Get()) == 3


def test_a_part_bounds_its_own_points(stage: Usd.Stage):
    """`extent` is what a consumer frustum-culls against."""
    lo, hi = part_mesh(stage, "Vine_0").GetExtentAttr().Get()
    assert tuple(lo) == pytest.approx((-0.02, 0.0, 0.0))
    assert tuple(hi) == pytest.approx((0.02, 0.0, 0.9))


def test_every_drawn_prim_carries_a_constant_display_color(stage: Usd.Stage):
    """The fallback for a renderer that reads no MDL, which resolves no surface
    from the bound material and lands here; at the wrong interpolation it falls
    through to white. The curve is held to the same rule: a flexible organ is
    drawn by it and by nothing else, and untinted it stands out white among the
    meshes it replaces."""
    drawn = [
        (part_mesh(stage, "Leaf_1"), (0.24, 0.42, 0.16)),
        (part_mesh(stage, "Vine_0"), (0.31, 0.24, 0.18)),
        (UsdGeom.BasisCurves(stage.GetPrimAtPath(CABLE)), (0.18, 0.44, 0.12)),
    ]
    for gprim, expected in drawn:
        primvar = gprim.GetDisplayColorPrimvar()
        assert primvar.GetInterpolation() == UsdGeom.Tokens.constant
        assert tuple(primvar.Get()[0]) == pytest.approx(expected)


def shader_inputs(stage: Usd.Stage, path: str) -> tuple[UsdShade.Shader, dict]:
    """The MDL shader bound to the prim at `path`, and its authored inputs.

    Goes through `MaterialBindingAPI` rather than the known path, so a material
    that is authored but not reachable by a binding fails here."""
    bound = UsdShade.MaterialBindingAPI(stage.GetPrimAtPath(path)).GetDirectBinding()
    material = UsdShade.Material(stage.GetPrimAtPath(bound.GetMaterialPath()))
    source = material.ComputeSurfaceSource("mdl")[0]
    return source, {i.GetBaseName(): i.Get() for i in source.GetInputs()}


@pytest.mark.parametrize(
    ("drawn", "module", "expected"),
    [
        # Wood: rough, dry, and the default material's opposite.
        (
            f"{PARTS}/Vine_0/{GEOM}",
            MDL_OPAQUE,
            {
                "diffuse_color_constant": (0.31, 0.24, 0.18),
                "reflection_roughness_constant": 0.85,
                "specular_level": 0.25,
                "metallic_constant": 0.0,
            },
        ),
        # A cane is a curve, not a mesh, and must not shade unlike the shoot it
        # stands in for -- same numbers, same module.
        (
            CABLE,
            MDL_OPAQUE,
            {
                "diffuse_color_constant": (0.18, 0.44, 0.12),
                "reflection_roughness_constant": 0.85,
                "specular_level": 0.25,
            },
        ),
        # A blade, on the one module with a subsurface term. `specular_level`
        # doubles onto OmniSurface's Fresnel weight and saturates there.
        (
            f"{PARTS}/Leaf_1/{GEOM}",
            MDL_TRANSLUCENT,
            {
                "diffuse_reflection_color": (0.24, 0.42, 0.16),
                "diffuse_reflection_weight": 1.0,
                "specular_reflection_roughness": 0.5,
                "specular_reflection_weight": 1.0,
                "thin_walled": True,
                "enable_diffuse_transmission": True,
                "subsurface_weight": 0.45,
                "subsurface_transmission_color": (0.24, 0.42, 0.16),
            },
        ),
    ],
    ids=["wood", "cane", "blade"],
)
def test_a_drawn_prim_binds_a_material_describing_its_surface(
    stage: Usd.Stage, drawn: str, module: tuple[str, str], expected: dict
):
    """Unbound, Kit shades the whole scene with one default surface tinted by
    `displayColor` -- a single roughness for bark, foliage and soil alike."""
    shader, inputs = shader_inputs(stage, drawn)
    asset, identifier = module

    assert shader.GetPrim().IsValid(), "no MDL surface reachable from the binding"
    assert shader.GetSourceAsset("mdl").path == asset
    assert shader.GetSourceAssetSubIdentifier("mdl") == identifier
    for name, value in expected.items():
        got = inputs[name]
        if isinstance(value, bool):
            assert got is value, name
        else:
            # Shader inputs are float32, so nothing here compares exactly.
            assert (tuple(got) if isinstance(value, tuple) else got) == pytest.approx(value), name


def test_a_material_travels_inside_the_part_it_shades(stage: Usd.Stage):
    """A binding target outside the referenced prim cannot be namespace-mapped
    and is dropped, so a material authored anywhere else would silently unbind
    on every instance -- which is thousands of leaves shaded as grey default."""
    prototype = stage.GetPrimAtPath(LEAF).GetPrototype()
    mesh = prototype.GetChild(GEOM)
    bound = UsdShade.MaterialBindingAPI(mesh).GetDirectBinding()

    assert bound.GetMaterialPath() == mesh.GetPath().AppendChild(MATERIAL)
    assert bound.GetMaterial().GetPrim().IsValid()


def test_a_material_offers_no_surface_outside_the_mdl_context(stage: Usd.Stage):
    """The export targets Kit. Authoring the universal `outputs:surface` as
    well would take `displayColor` away from every renderer that reads no MDL,
    which is the only colour those have."""
    material = UsdShade.Material(stage.GetPrimAtPath(f"{PARTS}/Vine_0/{GEOM}/{MATERIAL}"))

    assert material.ComputeSurfaceSource("mdl")[0].GetPrim().IsValid()
    assert not material.ComputeSurfaceSource()[0].GetPrim().IsValid()
    assert material.GetPrim().GetChild(SHADER).GetTypeName() == "Shader"


def test_a_part_coloured_per_point_shades_from_its_display_color(doc: dict, tmp_path: pathlib.Path):
    """OmniPBR takes one constant colour, so a part whose colour varies over it
    would draw in one colour in Kit; its surface reads the per-vertex
    `displayColor` instead, and is the universal one every renderer reads."""
    colors = [[0.5, 0.0, 0.0], [0.0, 0.5, 0.0], [0.0, 0.0, 0.5]]
    coloured = copy.deepcopy(doc)
    next(p for p in coloured["parts"] if p["name"] == "Vine_0")["colors"] = colors
    stage = build_stage(coloured, str(tmp_path / "coloured.usda"))

    primvar = part_mesh(stage, "Vine_0").GetDisplayColorPrimvar()
    assert primvar.GetInterpolation() == UsdGeom.Tokens.vertex
    assert [tuple(c) for c in primvar.Get()] == [tuple(c) for c in colors]

    material = UsdShade.Material(stage.GetPrimAtPath(f"{PARTS}/Vine_0/{GEOM}/{MATERIAL}"))
    shader = material.ComputeSurfaceSource()[0]
    assert shader.GetIdAttr().Get() == "UsdPreviewSurface"
    # Wood's reflectance of 0.25 is 1% at normal incidence.
    assert shader.GetInput("ior").Get() == pytest.approx(1.1 / 0.9)
    reader = shader.GetInput("diffuseColor").GetConnectedSources()[0][0].source
    assert UsdShade.Shader(reader.GetPrim()).GetIdAttr().Get() == "UsdPrimvarReader_float3"
    assert reader.GetInput("varname").Get() == "displayColor"


def image_file(doc: dict, index: int) -> str:
    """What the document's `index`th image is written as: its content's name."""
    return f"{hashlib.sha256(base64.b64decode(doc['images'][index]['png'])).hexdigest()[:16]}.png"


def preview_surface(stage: Usd.Stage, name: str) -> UsdShade.Shader:
    """The universal surface bound to a part's mesh."""
    bound = UsdShade.MaterialBindingAPI(part_mesh(stage, name).GetPrim()).GetDirectBinding()
    return bound.GetMaterial().ComputeSurfaceSource()[0]


def test_images_are_written_once_beside_the_stage_named_by_their_content(
    doc: dict, stage: Usd.Stage, tmp_path: pathlib.Path
):
    """A path names one image for good: a stage is renamed once written, the
    scenes of one cache folder share the folder, and Kit keeps the pixels of a
    path it has loaded. Three maps name two images, so two files, and a second
    scene in the folder writes neither again."""
    folder = tmp_path / TEXTURES
    files = {
        image_file(doc, i): base64.b64decode(image["png"]) for i, image in enumerate(doc["images"])
    }
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == files

    written = {p.name: p.stat().st_ino for p in folder.iterdir()}
    build_stage(doc, str(tmp_path / "again.usda"))
    assert {p.name: p.stat().st_ino for p in folder.iterdir()} == written


@pytest.mark.parametrize(
    ("surface_input", "texture", "image", "inputs"),
    [
        # sRGB, and the display colour where the file cannot be read.
        (
            "diffuseColor",
            COLOR_TEXTURE,
            0,
            {
                "sourceColorSpace": "sRGB",
                "wrapS": "repeat",
                "wrapT": "clamp",
                "fallback": (0.6, 0.2, 0.2, 1.0),
            },
        ),
        # Raw, scaled from a texel's [0, 1] onto a normal's [-1, 1], and the
        # surface's own normal where the file cannot be read, which Kit takes
        # an unscaled (0, 0, 1) for.
        (
            "normal",
            NORMAL_TEXTURE,
            1,
            {
                "sourceColorSpace": "raw",
                "wrapS": "clamp",
                "wrapT": "repeat",
                "scale": (2.0, 2.0, 2.0, 1.0),
                "bias": (-1.0, -1.0, -1.0, 0.0),
                "fallback": (0.0, 0.0, 1.0, 1.0),
            },
        ),
    ],
    ids=["color", "normal"],
)
def test_a_part_with_maps_reads_them_through_its_preview_surface(
    doc: dict,
    stage: Usd.Stage,
    tmp_path: pathlib.Path,
    surface_input: str,
    texture: str,
    image: int,
    inputs: dict,
):
    """Each map is a texture wrapping as its image's `repeat` says, reading
    `st` through the one reader both share, and naming its file relative to
    the stage."""
    surface = preview_surface(stage, "Mapped_0")
    material = surface.GetPath().GetParentPath()
    assert surface.GetIdAttr().Get() == "UsdPreviewSurface"
    (source,) = surface.GetInput(surface_input).GetConnectedSources()[0]
    assert (source.source.GetPath(), source.sourceName) == (material.AppendChild(texture), "rgb")
    shader = UsdShade.Shader(source.source.GetPrim())
    assert shader.GetIdAttr().Get() == "UsdUVTexture"
    for name, value in inputs.items():
        got = shader.GetInput(name).Get()
        assert (tuple(got) if isinstance(value, tuple) else got) == pytest.approx(value), name

    file = shader.GetInput("file").Get()
    assert file.path == f"./{TEXTURES}/{image_file(doc, image)}"
    assert pathlib.Path(file.resolvedPath) == tmp_path / TEXTURES / image_file(doc, image)

    reader = shader.GetInput("st").GetConnectedSources()[0][0].source
    assert reader.GetPath() == material.AppendChild(ST_READER)
    assert UsdShade.Shader(reader.GetPrim()).GetIdAttr().Get() == "UsdPrimvarReader_float2"
    assert reader.GetInput("varname").Get() == "st"


def test_st_is_the_documents_uvs_with_v_flipped(doc: dict, stage: Usd.Stage):
    """The document's v runs down an image from its top-left corner and USD's
    t up it, on every part with `uvs`, mapped or not."""
    for part in (p for p in doc["parts"] if "uvs" in p):
        st = UsdGeom.PrimvarsAPI(part_mesh(stage, part["name"])).GetPrimvar("st").Get()
        assert [tuple(c) for c in st] == [(u, 1.0 - v) for u, v in part["uvs"]], part["name"]


def test_a_part_with_only_a_normal_map_keeps_its_constant_colour(stage: Usd.Stage):
    """With neither `colors` nor a colour map, the display colour is the only
    diffuse colour there is."""
    surface = preview_surface(stage, "Bumped_0")
    diffuse = surface.GetInput("diffuseColor")
    assert not diffuse.HasConnectedSource()
    assert tuple(diffuse.Get()) == pytest.approx((0.3, 0.3, 0.3))
    assert surface.GetInput("normal").HasConnectedSource()


def test_a_colour_map_takes_the_place_of_colours_per_point(doc: dict, tmp_path: pathlib.Path):
    """A part with both shades from its map, and keeps its `displayColor` per
    point for a consumer that reads no image."""
    both = copy.deepcopy(doc)
    colors = [[0.6, 0.2, 0.2], [0.3, 0.1, 0.1], [0.1, 0.1, 0.1]]
    next(p for p in both["parts"] if p["name"] == "Mapped_0")["colors"] = colors
    stage = build_stage(both, str(tmp_path / "both.usda"))

    (source,) = preview_surface(stage, "Mapped_0").GetInput("diffuseColor").GetConnectedSources()[0]
    assert source.source.GetPath().name == COLOR_TEXTURE
    primvar = part_mesh(stage, "Mapped_0").GetDisplayColorPrimvar()
    assert primvar.GetInterpolation() == UsdGeom.Tokens.vertex


def _name_a_missing_image(doc: dict) -> None:
    next(p for p in doc["parts"] if p["name"] == "Bumped_0")["normal_map"] = "Missing"


def _break_an_image(doc: dict) -> None:
    doc["images"][0]["png"] = "@@@@"


def _name_an_unknown_up_axis(doc: dict) -> None:
    doc["up_axis"] = "Q"


@pytest.mark.parametrize(
    ("damage", "error"),
    [
        (_name_a_missing_image, "Bumped_0.*'Missing'"),
        (_break_an_image, "image 'Mapped_0_color' is not base64"),
        (_name_an_unknown_up_axis, "up axis 'Q'"),
    ],
)
def test_a_broken_document_is_refused_before_the_stage_is_written(
    doc: dict, tmp_path: pathlib.Path, damage: Callable[[dict], None], error: str
):
    """A hand-edited document fails loudly, rather than drawing untextured or
    on its side, and leaves no stage file, so the build can be run again at
    its path."""
    broken = copy.deepcopy(doc)
    damage(broken)
    with pytest.raises(ValueError, match=error):
        build_stage(broken, str(tmp_path / "broken.usda"))
    assert not list(tmp_path.iterdir())


def test_optional_attributes_are_authored_only_where_the_document_has_them(
    stage: Usd.Stage,
):
    """A blade is a surface with no inside and has to be drawn from behind;
    wood is not, and must not pay for double-sided shading."""
    leaf = part_mesh(stage, "Leaf_1")
    vine = part_mesh(stage, "Vine_0")

    assert leaf.GetDoubleSidedAttr().Get() is True
    assert vine.GetDoubleSidedAttr().Get() is False

    assert vine.GetNormalsAttr().Get() is not None
    assert vine.GetNormalsInterpolation() == UsdGeom.Tokens.vertex
    assert leaf.GetNormalsAttr().Get() is None

    assert UsdGeom.PrimvarsAPI(leaf).HasPrimvar("st")
    assert not UsdGeom.PrimvarsAPI(vine).HasPrimvar("st")


def test_a_part_that_is_its_own_collider_says_how_it_collides(stage: Usd.Stage):
    """Exact triangles, which only a static collider may be -- and nothing in
    the scene is a rigid body. Without the approximation USD defaults to
    convexHull, which turns a hollow of ground into a lid over it."""
    ground = part_mesh(stage, "Terrain_0").GetPrim()
    assert ground.HasAPI(UsdPhysics.CollisionAPI)
    assert UsdPhysics.MeshCollisionAPI(ground).GetApproximationAttr().Get() == "none"
    assert UsdPhysics.CollisionAPI(ground).GetCollisionEnabledAttr().Get() is True

    assert not part_mesh(stage, "Vine_0").GetPrim().HasAPI(UsdPhysics.CollisionAPI)


def test_a_ground_that_is_a_height_field_says_at_what_spacing(stage: Usd.Stage):
    """MuJoCo collides a mesh as its convex hull; Newton reads this attribute
    and rasterizes the ground into a height field instead, which collides as
    the ground actually is."""
    ground = part_mesh(stage, "Terrain_0").GetPrim()
    assert ground.GetAttribute("newton:heightfield:resolution").Get() == 0.5

    assert not part_mesh(stage, "Vine_0").GetPrim().HasAttribute("newton:heightfield:resolution")


def test_a_collider_reaches_a_prim_physics_can_find(stage: Usd.Stage):
    """The collision schema lives inside the part, so it arrives through the
    reference. That only reaches a real prim while the reference stays
    un-instanced: inside a prototype it would be an instance proxy, which is
    why the generator gives instancing up for the one part this applies to --
    there is a single ground, so it shares nothing either way."""
    terrain = stage.GetPrimAtPath(TERRAIN)
    assert not terrain.IsInstanceable()
    assert stage.GetPrimAtPath(f"{TERRAIN}/{GEOM}").HasAPI(UsdPhysics.CollisionAPI)


# --- the prim tree --------------------------------------------------


def test_the_hierarchy_becomes_prim_paths(stage: Usd.Stage):
    """The paths are the product: a downstream Isaac config keys on them."""
    for path in [f"{ROOT}/Planting", f"{ROOT}/Planting/Row_00", VINE, LEAF]:
        assert stage.GetPrimAtPath(path).IsValid(), path


def test_a_grouping_prim_keeps_its_declared_type(stage: Usd.Stage):
    """A row carries no transform of its own -- its plants are each draped
    onto terrain a single row transform could not follow."""
    assert stage.GetPrimAtPath(f"{ROOT}/Planting/Row_00").GetTypeName() == "Scope"


def test_a_referencing_prim_takes_its_type_from_the_part(stage: Usd.Stage):
    """Defined typeless on purpose, so the part's own type composes in rather
    than competing with a local opinion."""
    wood = stage.GetPrimAtPath(f"{VINE}/Wood")
    assert wood.GetTypeName() == "Xform"
    assert wood.IsInstanceable()


def test_a_reference_puts_its_geometry_in_a_shared_prototype(stage: Usd.Stage):
    """The payoff: the mesh lives in the prototype, so thousands of instances
    cost one copy of the points between them. An instance's descendants are
    not addressable in exchange, which is why nothing is authored under one."""
    wood = stage.GetPrimAtPath(f"{VINE}/Wood")
    assert not wood.GetChildren(), "the instance itself exposes no descendants"

    prototype = wood.GetPrototype()
    assert prototype.IsValid()
    geom = UsdGeom.Mesh(prototype.GetChild(GEOM))
    assert len(geom.GetPointsAttr().Get()) == 3


def test_instances_of_one_part_share_a_single_prototype(stage: Usd.Stage):
    """Two prims referencing the same part must land on the same prototype, or
    the instancing is bookkeeping that saves nothing."""
    twin = stage.DefinePrim(f"{VINE}/Wood_Twin")
    twin.GetReferences().AddInternalReference(f"{PARTS}/Vine_0")
    twin.SetInstanceable(True)

    original = stage.GetPrimAtPath(f"{VINE}/Wood")
    assert twin.GetPrototype() == original.GetPrototype()


@pytest.mark.parametrize(
    ("name", "value_type", "value"),
    [
        ("flag", Sdf.ValueTypeNames.Bool, True),
        ("count", Sdf.ValueTypeNames.Int, 3),
        # Whole, so it has to come back a float rather than the int it reads as.
        ("share", Sdf.ValueTypeNames.Float, 1.0),
        ("offset", Sdf.ValueTypeNames.Float3, Gf.Vec3f(0.0, 0.1, 0.2)),
        ("label", Sdf.ValueTypeNames.String, "edge"),
    ],
)
def test_a_nodes_attributes_are_typed_custom_attributes_in_the_generators_namespace(
    stage: Usd.Stage, name: str, value_type: Sdf.ValueTypeName, value: object
):
    """Typed by the JSON value alone, and namespaced so a label cannot collide
    with a schema's attribute or another generator's."""
    attribute = stage.GetPrimAtPath(LEAF).GetAttribute(f"vinery_lab:{name}")
    assert attribute.IsCustom()
    assert attribute.GetTypeName() == value_type
    assert attribute.Get() == value
    assert type(attribute.Get()) is type(value)


def test_an_instances_attributes_stay_on_the_instance(stage: Usd.Stage):
    """Readable per prim off the instance itself, absent from the part every
    instance shares, and no reason for a second prototype."""
    leaf = stage.GetPrimAtPath(LEAF)
    assert leaf.IsInstance()
    assert leaf.GetAttribute("vinery_lab:flag").Get() is True
    assert not stage.GetPrimAtPath(f"{PARTS}/Leaf_1").GetAttribute("vinery_lab:flag")

    twin = stage.DefinePrim(f"{LEAF}_Twin")
    twin.GetReferences().AddInternalReference(f"{PARTS}/Leaf_1")
    twin.SetInstanceable(True)
    assert twin.GetPrototype() == leaf.GetPrototype()


def test_an_attribute_with_no_usd_type_is_refused(doc: dict, tmp_path: pathlib.Path):
    """A hand-edited document fails loudly rather than losing the value."""
    labelled = copy.deepcopy(doc)
    labelled["root"]["attributes"] = {"nothing": None}
    with pytest.raises(ValueError, match="no USD type"):
        build_stage(labelled, str(tmp_path / "untyped.usda"))


def test_a_collision_proxy_is_a_capsule_no_renderer_draws(stage: Usd.Stage):
    """A capsule because PhysX has no native cylinder, and a prim of its own
    because the geometry beside it is too detailed to collide with. `guide`
    keeps it out of a render; physics reads collision regardless of purpose."""
    prim = stage.GetPrimAtPath(f"{VINE}/Collision")
    capsule = UsdGeom.Capsule(prim)

    assert prim.GetTypeName() == "Capsule"
    assert prim.HasAPI(UsdPhysics.CollisionAPI)
    assert capsule.GetPurposeAttr().Get() == UsdGeom.Tokens.guide
    assert capsule.GetRadiusAttr().Get() == pytest.approx(0.05)
    # `height` is the cylindrical section alone, so the capsule reaches
    # `height / 2 + radius` either side of its origin.
    assert capsule.GetHeightAttr().Get() == pytest.approx(0.85)
    assert capsule.GetAxisAttr().Get() == UsdGeom.Tokens.z, "USD's default, unauthored"
    lo, hi = capsule.GetExtentAttr().Get()
    assert tuple(lo) == pytest.approx((-0.05, -0.05, -0.475))
    assert tuple(hi) == pytest.approx((0.05, 0.05, 0.475))


def test_a_collision_proxy_is_placed_like_any_other_prim(stage: Usd.Stage):
    """A capsule is centered on its own origin, so where it ends up is the
    whole of where it covers: the trunk's runs from below ground to the head
    of a vine standing at (1, 2)."""
    world = UsdGeom.Xformable(
        stage.GetPrimAtPath(f"{VINE}/Collision")
    ).ComputeLocalToWorldTransform(Usd.TimeCode.Default())
    assert tuple(world.ExtractTranslation()) == pytest.approx((1.0, 2.0, 0.425))


# --- flexible organs ------------------------------------------------


def test_a_flexible_organ_is_a_curve_a_solver_can_recognise(stage: Usd.Stage):
    """Only a *linear*, *non-periodic* curve carrying the sim schema imports as
    a cable; anything else is skipped with a warning and simulates as nothing.
    One curve per prim, or the importer welds them into one articulation.

    It is `guide`, so nothing draws it: a curve whose points move every frame
    renders with a visible glitch, and the organ is drawn by a mesh on each rod
    segment instead. The importer buckets a cable on type and schema alone, so
    purpose does not hide it from the solver."""
    prim = stage.GetPrimAtPath(CABLE)
    curves = UsdGeom.BasisCurves(prim)

    assert prim.GetTypeName() == "BasisCurves"
    assert "PhysicsCurvesDeformableSimAPI" in applied_schemas(prim)
    assert prim.HasAPI(UsdPhysics.CollisionAPI)
    assert curves.GetTypeAttr().Get() == UsdGeom.Tokens.linear
    assert curves.GetWrapAttr().Get() == UsdGeom.Tokens.nonperiodic
    assert curves.GetPurposeAttr().Get() == UsdGeom.Tokens.guide
    assert list(curves.GetCurveVertexCountsAttr().Get()) == [4]
    assert tuple(curves.GetPointsAttr().Get()[1]) == pytest.approx((0.04, 0.0, 0.02))
    # Drawn tapering, one width per point, and simulated at the same taper. No
    # importer reads `widths`, so the rod's diameters are authored again.
    taper = [0.012, 0.011, 0.01, 0.009]
    assert list(curves.GetWidthsAttr().Get()) == pytest.approx(taper)
    assert curves.GetWidthsInterpolation() == UsdGeom.Tokens.vertex
    assert list(prim.GetAttribute("physics:thicknesses").Get()) == pytest.approx(taper)
    assert prim.GetAttribute("physics:thicknesses:elementType").Get() == "point"


def test_a_flexible_organ_frames_its_segments_by_its_normals(stage: Usd.Stage, doc: dict):
    """One normal per point, at `vertex` interpolation, as the document gives
    them: the importer turns each segment's body to put its +Y on the normal
    of the point the segment leaves, so a body starts in the frame its prim
    was authored at. Any interpolation that is not one per point (`vertex`
    or `varying`), or a count that is not one per point, and the importer
    drops them and frames the curve in the world."""
    curves = UsdGeom.BasisCurves(stage.GetPrimAtPath(CABLE))

    def nodes(node: dict):
        yield node
        for child in node.get("children", ()):
            yield from nodes(child)

    (cable,) = [node["cable"] for node in nodes(doc["root"]) if node.get("cable")]
    authored = [tuple(n) for n in curves.GetNormalsAttr().Get()]
    assert authored == [pytest.approx(tuple(n)) for n in cable["normals"]]
    assert curves.GetNormalsInterpolation() == UsdGeom.Tokens.vertex


def test_a_cable_bounds_the_widths_it_is_drawn_at(stage: Usd.Stage):
    """A `Boundable` bounds what it would draw, and a curve draws as wide as
    its widths round its centerline -- a tube, or with normals a ribbon -- so
    the box has to clear the widths as well as the points, which is what
    `ComputeExtent` adds and a box around the points alone does not. Authored
    even though the cable is `guide`: it is what a consumer showing guides
    culls against."""
    curves = UsdGeom.BasisCurves(stage.GetPrimAtPath(CABLE))
    lo, hi = curves.GetExtentAttr().Get()
    reach = max(curves.GetWidthsAttr().Get()) / 2.0
    points = curves.GetPointsAttr().Get()
    for axis in range(3):
        assert lo[axis] == pytest.approx(min(p[axis] for p in points) - reach)
        assert hi[axis] == pytest.approx(max(p[axis] for p in points) + reach)


def test_a_flexible_organ_binds_the_material_it_bends_by(stage: Usd.Stage):
    """The importer reads stiffness off the *bound* material. Without the
    binding it silently substitutes its own defaults, which are stiff enough
    that nothing visibly moves."""
    prim = stage.GetPrimAtPath(CABLE)
    material = stage.GetPrimAtPath(f"{CABLE}/{CABLE_MATERIAL}")

    bound = UsdShade.MaterialBindingAPI(prim).GetDirectBinding("physics")
    assert bound.GetMaterialPath() == material.GetPath()
    assert "PhysicsCurvesDeformableMaterialAPI" in applied_schemas(material)
    assert material.GetAttribute("physics:youngsModulus").Get() > 0.0
    assert material.GetAttribute("physics:density").Get() > 0.0


def test_a_flexible_organ_is_bolted_down_by_its_leading_masses(stage: Usd.Stage):
    """A rod floats free otherwise. A point is a junction, not a body -- the
    importer splits its mass between the segments either side of it -- so the
    two zeroes make the first segment massless, which Newton simulates as
    static in position and orientation both."""
    prim = stage.GetPrimAtPath(CABLE)
    masses = list(prim.GetAttribute("physics:masses").Get())

    # One per control point, untyped, or the importer ignores the array.
    assert len(masses) == 4
    assert not prim.HasAttribute("physics:masses:elementType")
    assert masses[:2] == [0.0, 0.0]
    # Every other point the cross-section at its own diameter over half of
    # each segment it joins, authored masses replacing the taper's, and the
    # load hanging from it on top.
    points = prim.GetAttribute("points").Get()
    widths = prim.GetAttribute("widths").Get()
    spans = [math.dist(a, b) for a, b in zip(points, points[1:])]
    density = stage.GetPrimAtPath(f"{CABLE}/{CABLE_MATERIAL}").GetAttribute("physics:density").Get()
    for index, joined, load in ((2, spans[1] + spans[2], 0.0), (3, spans[2], 0.05)):
        area = math.pi * (widths[index] / 2.0) ** 2
        assert masses[index] == pytest.approx(density * area * joined / 2.0 + load), index


def test_a_transform_round_trips_through_the_op_stack(stage: Usd.Stage):
    xformable = UsdGeom.Xformable(stage.GetPrimAtPath(VINE))
    assert [op.GetOpName() for op in xformable.GetOrderedXformOps()] == [
        "xformOp:translate",
        "xformOp:orient",
        "xformOp:scale",
    ]
    translate, _, scale = xformable.GetOrderedXformOps()
    assert tuple(translate.Get()) == (1.0, 2.0, 0.0)
    assert tuple(scale.Get()) == (1.0, 1.0, 1.0)


def test_a_quaternion_keeps_its_real_part_in_usds_order(stage: Usd.Stage):
    """The document is xyzw and Gf.Quatf is real-first. Getting this backwards
    yields a scene that is plausibly wrong rather than obviously wrong."""
    _, orient, _ = UsdGeom.Xformable(stage.GetPrimAtPath(f"{VINE}/Shoot_00")).GetOrderedXformOps()
    quat = orient.Get()

    assert quat.GetReal() == pytest.approx(0.7071068)
    assert tuple(quat.GetImaginary()) == pytest.approx((0.0, 0.0, 0.7071068))

    # A quarter turn about +Z takes +X onto +Y.
    turned = Gf.Rotation(Gf.Quatd(quat)).TransformDir(Gf.Vec3d(1, 0, 0))
    assert tuple(turned) == pytest.approx((0.0, 1.0, 0.0), abs=1e-6)


def test_a_deep_transform_composes_onto_its_ancestors(stage: Usd.Stage):
    """Vine at (1,2,0), shoot 0.8 up and turned a quarter turn, leaf 0.05
    along the shoot's local +X -- which the turn puts along world +Y."""
    world = UsdGeom.Xformable(stage.GetPrimAtPath(LEAF)).ComputeLocalToWorldTransform(
        Usd.TimeCode.Default()
    )
    assert tuple(world.ExtractTranslation()) == pytest.approx((1.0, 2.05, 1.0), abs=1e-6)


# --- skins ----------------------------------------------------------


def test_a_skin_is_bound_to_a_joint_per_segment_at_its_rest_frame(stage: Usd.Stage):
    """A `SkelRoot` holding the skin, a never-instanced reference to its
    part; a skeleton of the segments' prims, bound and resting at their
    frames, posed by an animation that starts there; each point bound to
    three joints, its weights adding up to one."""
    root = stage.GetPrimAtPath(SKIN)
    assert root.IsA(UsdSkel.Root)
    assert not stage.GetPrimAtPath(f"{SKIN}/Mesh").IsInstanceable()
    skeleton = UsdSkel.Skeleton(stage.GetPrimAtPath(f"{SKIN}/{SKELETON}"))
    joints = ["Cable_edge_body_0", "Cable_edge_body_1", "Cable_edge_body_2"]
    assert list(skeleton.GetJointsAttr().Get()) == joints
    binds = [c for m in skeleton.GetBindTransformsAttr().Get() for c in m.ExtractTranslation()]
    assert binds == pytest.approx([0.02, 0.0, 0.01, 0.045, 0.0, 0.04, 0.05, 0.0, 0.085])
    assert skeleton.GetRestTransformsAttr().Get() == skeleton.GetBindTransformsAttr().Get()
    animation = UsdSkel.BindingAPI(skeleton).GetAnimationSource()
    assert animation.GetPath() == f"{SKIN}/{ANIMATION}"
    rest = [c for t in UsdSkel.Animation(animation).GetTranslationsAttr().Get() for c in t]
    assert rest == pytest.approx(binds)

    mesh = stage.GetPrimAtPath(f"{SKIN}/Mesh/{GEOM}")
    binding = UsdSkel.BindingAPI(mesh)
    assert binding.GetSkeletonRel().GetTargets() == [skeleton.GetPath()]
    indices, weights = binding.GetJointIndicesPrimvar(), binding.GetJointWeightsPrimvar()
    assert (indices.GetElementSize(), indices.GetInterpolation()) == (3, UsdGeom.Tokens.vertex)
    assert max(indices.Get()) == 2
    sums = [sum(weights.Get()[i : i + 3]) for i in range(0, len(weights.Get()), 3)]
    assert sums == pytest.approx([1.0] * 8)
    along = UsdGeom.PrimvarsAPI(mesh).GetPrimvar(ALONG).Get()
    assert list(along) == [0.0, 0.0, 1.0, 1.0, 2.0, 2.0, 3.0, 3.0]


def test_a_skins_weights_hand_a_point_on_from_joint_to_joint():
    """At a rod's first point a skin's point follows the first joint alone,
    at its last the last alone, and between them three, by a quadratic
    B-spline: a quarter along the second segment, mostly its own joint."""
    indices, weights = skin_weights([0.0, 1.25, 3.0])
    assert indices == [0, 0, 1, 0, 1, 2, 1, 2, 2]
    assert weights == pytest.approx([0.5, 0.5, 0.0, 0.28125, 0.6875, 0.03125, 0.0, 0.5, 0.5])


def test_a_skin_posed_at_rest_lies_where_it_was_built(stage: Usd.Stage):
    """Skinned by USD's own reference code at its animation's rest pose, the
    skin's every point stays where the part put it."""
    root = UsdSkel.Root(stage.GetPrimAtPath(SKIN))
    cache = UsdSkel.Cache()
    cache.Populate(root, Usd.PrimDefaultPredicate)
    (binding,) = cache.ComputeSkelBindings(root, Usd.PrimDefaultPredicate)
    joints = cache.GetSkelQuery(binding.GetSkeleton()).ComputeSkinningTransforms(
        Usd.TimeCode.Default()
    )
    (target,) = binding.GetSkinningTargets()
    points = UsdGeom.Mesh(target.GetPrim()).GetPointsAttr().Get()
    skinned = Vt.Vec3fArray(points)
    assert target.ComputeSkinnedPoints(joints, skinned, Usd.TimeCode.Default())
    assert [c for p in skinned for c in p] == pytest.approx(
        [c for p in points for c in p], abs=1e-7
    )


# --- guards ---------------------------------------------------------


def test_an_unknown_format_version_is_refused(doc: dict, tmp_path: pathlib.Path):
    """A stale cached document must fail loudly rather than compose into
    something subtly wrong."""
    with pytest.raises(ValueError, match="format"):
        build_stage({**doc, "format": 999}, str(tmp_path / "stale.usda"))


def test_the_stage_survives_a_round_trip_through_disk(doc: dict, tmp_path: pathlib.Path):
    """What Isaac Lab actually opens is the file, not the in-memory stage."""
    from misina_lab.usd import build_usd

    path = tmp_path / "scene.usda"
    build_usd(doc, str(path))
    assert path.exists()

    reopened = Usd.Stage.Open(str(path))
    assert UsdGeom.GetStageUpAxis(reopened) == UsdGeom.Tokens.z
    assert reopened.GetDefaultPrim().GetPath() == ROOT
    assert reopened.GetPrimAtPath(LEAF).IsInstanceable()
