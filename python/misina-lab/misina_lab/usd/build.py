"""Building a USD stage from a scene document.

This module is where *all* of the project's USD knowledge lives. The Rust
generator owns the scene -- what geometry exists, where it goes, what
references what -- and hands it over as the plain JSON document described in
`crates/misina-lab/src/scene/doc.rs`. Everything below is USD's side of that
line: prim types,
schemas, composition arcs and stage metadata.

Every rule below fails *silently* if dropped.

Stage metadata
    ``upAxis`` and ``metersPerUnit`` are root-layer-only metadata and do not
    compose through references or payloads, so a consumer cannot correct for a
    stage that declares the wrong one. USD also defaults to Y-up when ``upAxis``
    is unauthored, which means leaving it unset is not neutral -- it is wrong,
    for a scene whose only export target is robotics simulation (Isaac Lab and
    ROS, both REP-103 right-handed Z-up). The document carries the convention
    and this module authors what it is told.

The parts library lives *inside* the default prim
    ``/<Root>/parts``, not ``/parts``, for the root the document names.
    Everything the scene is made of hangs
    off one prim, so a consumer referencing the layer gets a complete asset.
    It also keeps the door open for relationships: relationship targets --
    material bindings, physics joint bodies, a ``PointInstancer``'s
    ``prototypes`` -- are namespace-mapped through composition arcs, and a
    target outside the referenced subtree cannot be mapped and is dropped
    outright. Composition arcs may leave the default prim; targets may not.

...and it is a ``class``
    Prototypes are otherwise ordinary defined prims, and a renderer would draw
    the library as a pile of geometry stacked at the origin. ``class`` makes the
    subtree abstract, which traversals skip, while references still resolve
    against it by path. It is preferred over a ``visibility = "invisible"``
    opinion, which would ride along into every consumer that references the
    layer.

``subdivisionScheme = "none"``
    USD's default is ``catmullClark``, which declares every mesh here a
    subdivision *cage* rather than the surface it is. Anything that honours it
    -- Isaac, usdview, anything on Hydra -- rounds the drawn teeth off a leaf
    margin and sands away the bark ridges the strand kernel exists to produce.

``extent``
    What a consumer frustum-culls against. Unauthored, it has to walk every
    point of every prim to find one, and we already hold the points.

``displayColor`` at ``constant`` interpolation
    The fallback channel, for a consumer that resolves no material -- Hydra
    Storm and usdview, which read no MDL. Still authored on every drawn prim,
    and still the colour the materials below are built from, so the two cannot
    drift apart. A part whose document carries ``colors`` gets it at
    ``vertex`` interpolation instead, one colour per point.

Every drawn prim binds an MDL material of its own
    Unbound, Kit shades the whole scene with one default surface tinted by
    ``displayColor``: a single roughness and a single specular level for bark,
    foliage and soil alike. The document carries a surface response per part,
    and this module turns each into a material.

    The target is Kit/Omniverse, so the shaders are MDL and the universal
    ``outputs:surface`` is left unauthored -- a renderer that reads no MDL
    resolves no surface for its context and falls back to ``displayColor``,
    which is authored above.

    A material is authored as a **child of the prim it shades**, which is what
    keeps it inside the subtree a reference maps: a binding whose target lands
    outside the referenced prim cannot be namespace-mapped and is dropped, so
    a material in a scope of its own would silently unbind on every instance.

    ``OmniPBR`` for an opaque surface. A translucent one -- a leaf blade --
    needs ``OmniSurface``, the only stock Kit material with a subsurface term,
    and pairs it with ``thin_walled``: a blade has no interior, and thin-walled
    turns the subsurface term into a second, flipped diffuse lobe rather than a
    volume, which is both what a backlit leaf looks like and far cheaper than
    volumetric scattering at a canopy's instance count.

A part coloured per point or carrying maps binds a ``UsdPreviewSurface`` instead
    OmniPBR takes one constant diffuse colour and reads no primvar, so a part
    whose colour varies over it would draw in a single colour in Kit. Its
    material is a ``UsdPreviewSurface`` whose ``diffuseColor`` is connected to
    a ``UsdPrimvarReader_float3`` reading ``displayColor``, or, for a part
    with a ``color_map``, to the texture reading that. That is the universal
    ``outputs:surface``, which Kit renders as well as Storm, so the one
    material serves every renderer and there is no fallback left to keep. It
    has no translucency term, so a translucent part shaded this way draws
    opaque.

``st`` is the document's ``uvs`` with v flipped
    In the document (0, 0) is an image's top-left corner and v runs down it,
    as the viewer drawing the same mesh reads it. USD's ``t`` runs up, so
    every part with ``uvs`` gets ``st = (u, 1 - v)``, maps or not.

A part's maps are image files beside the stage, named by their content
    ``color_map`` and ``normal_map`` name entries of the document's
    ``images``, each a whole PNG file. Each is written once, to
    ``textures/<first 16 hex digits of its SHA-256>.png`` beside the stage
    file, and referenced as the relative ``./textures/<hash>.png``. A path
    names one image for good: a stage is written under a temporary name and
    renamed, every scene of one cache folder shares the ``textures/`` in it,
    and Kit's texture cache keeps the pixels of a path it has loaded, so a
    file that changed under the same path could draw stale. A file already
    there is not written again.

    Both textures read ``st`` through one ``UsdPrimvarReader_float2``, and
    wrap per axis as the image's ``repeat`` says, clamping where it does not
    repeat. The colour map is sRGB and is the diffuse colour in place of
    ``displayColor`` and ``colors``, which stay authored for a consumer that
    reads no images; the display colour is also the texture's fallback. The
    normal map is tangent space in the OpenGL convention, green toward the
    image's top, which is +t; it is read raw and scaled from [0, 1] onto
    [-1, 1]. Its fallback is (0, 0, 1), which Kit, handing a fallback on
    unscaled, shades as the surface's own normal. A part with a normal map
    and neither ``colors`` nor a colour map takes its constant display colour
    as the diffuse colour.

A part is an ``Xform`` *wrapping* its mesh, not a bare ``Mesh``
    This is what makes ``instanceable`` do anything at all. A USD instance
    shares its *descendants* through a prototype; the instance prim's own
    attributes stay authored on the instance. Referencing a bare ``Mesh`` and
    marking it instanceable therefore yields an empty prototype and N copies of
    the points -- perfectly valid, drawn correctly, and with none of the
    sharing that was the point. Wrapping the mesh one level down puts the
    geometry inside the prototype, where thousands of instances share it.

A referencing prim is defined *typeless*
    The referenced part supplies the type. Defining the prim as an ``Xform``
    first would leave a local type opinion competing with the referenced one.

``instanceable`` on referencing prims
    What makes tens of thousands of individually addressable leaf prims
    affordable: the paths stay real while the renderer draws one prototype per
    part. Safe because a referencing prim authors no children of its own -- an
    instanceable prim's *authored* descendants would be unreachable, while the
    one composed in through the reference is exactly what lands in the
    prototype. The exporter enforces the no-authored-children half on the Rust
    side.

Colliders are authored where physics can reach them
    Nothing here is a rigid body -- a generated scene stands still -- so a collider is
    a static one, which is what lets the ground collide as an exact triangle
    mesh (``physics:approximation = "none"``, illegal on a dynamic collider).

    The ground's collision schema lives *inside* its part, so it composes in
    through the reference; the generator keeps every prim referencing such a
    part non-instanceable, because a collider inside a prototype is reachable
    only through an instance proxy. The ground also carries
    ``newton:heightfield:resolution``, its grid spacing in meters: Newton
    rasterizes it into a height field at that spacing rather than handing
    MuJoCo a mesh, which MuJoCo would collide as its convex hull. Everything else a robot bumps into is a
    ``Capsule`` prim of its own -- the only round shape PhysX has natively,
    needing no cooking -- marked ``purpose = "guide"`` so no renderer draws it.

A flexible organ is a curve and the material it bends by
    A ``BasisCurves`` carrying ``PhysicsCurvesDeformableSimAPI`` is imported as a
    rod: one capsule body per segment, joined by spring joints. Three things
    make that work, and dropping any of them leaves a curve that does nothing.

    * The curve must be **linear** and **non-periodic**; anything else is
      skipped with a warning rather than refused.
    * Stiffness and density are read off a *bound* ``PhysicsCurvesDeformableMaterialAPI``
      material. Without the binding the importer falls back to defaults stiff
      enough that nothing visibly bends.
    * A rod floats free. What holds it is ``physics:masses``: a massless
      segment is a static one, so zeroing the leading points bolts the curve to
      where it was authored. See `_cable_point_masses`.

    The rod tapers as the curve is drawn. The importer reads no ``widths``, so
    ``physics:thicknesses`` repeats them, one diameter per point: each
    segment's capsule is the mean of its two ends, and each joint bends as
    stiffly as the diameter at its point. Unauthored, every capsule is a
    millimetre across.

    Each segment's body is framed by the curve's ``normals``, one per point at
    ``vertex`` interpolation: the importer turns the body about its segment to
    put its +Y on the normal of the point the segment leaves. The document's
    normals are the frames the segments' own prims are authored at, so a body
    starts where its prim is and whatever rides the prim stays where it was
    put. Unauthored, the importer frames the curve in the world instead, and
    twists a body off its prim by as much as half a turn.

    Only Newton's VBD solver simulates one. Under every other backend nothing
    drives the segment prims, so a flexible organ draws correctly at its rest
    shape and never moves.

A rod's skin is a ``SkelRoot`` holding a mesh bound to a joint per segment
    A part with ``along`` is a rod's skin, and binds itself: each point to
    three joints at the weights `skin_weights` gives it, as
    ``primvars:skel:jointIndices`` and ``primvars:skel:jointWeights``, with
    ``along`` kept beside them as a primvar of its own for a cut to read. The
    node carrying a ``skin`` is the ``SkelRoot`` holding a reference to it.
    Under it go a ``Skeleton`` with a joint per segment, named after the
    segment's prim and bound at its rest frame, and the ``SkelAnimation``
    posing it, authored at that rest pose for a consumer to overwrite with
    the bodies' poses. ``skel:skeleton`` is authored on the mesh itself,
    inside the reference, rather than inherited from the ``SkelRoot``.

    A skin is never instanceable: a skeleton outside a prototype cannot pose
    the mesh inside it. Where nothing poses it, a skin draws at its rest
    shape, as a rod's tubes do where nothing drives the segment prims.

Custom attributes are authored on the prim itself, in the generator's namespace
    A node's ``attributes`` become ``<namespace>:<name>``, where the document's
    ``namespace`` is the generator's Python package, so a label cannot collide
    with a schema's attribute or with another generator's. Each is ``custom``,
    since no schema declares it, and typed by the JSON value it arrived as.
    See `_ATTRIBUTE_TYPES`.

    On an instanceable referencing prim they are local opinions on the
    instance, as its transform is: an instance's own properties are not part
    of the prototype, so each stays readable per prim through the ordinary
    ``GetAttribute`` and none splits the prototype the instances share. That
    is why `_author_node` authors them on the node's own spec and nowhere
    else -- inside the part they would hold one value for every instance, and
    below the instance they would not be reachable at all.

``xformOp:orient`` rather than ``xformOp:rotateXYZ``
    USD's ``rotateXYZ`` and Bevy's Euler conventions disagree about intrinsic
    versus extrinsic composition, and a mismatch produces a scene that is
    plausibly wrong rather than obviously wrong. The document carries
    quaternions; there is no convention left to disagree about.

The prim tree is authored through ``Sdf``, not the ``Usd`` stage API
    ``Sdf.CreatePrimInLayer`` and ``Sdf.AttributeSpec`` write layer specs
    directly, inside one ``Sdf.ChangeBlock``; ``Usd.Stage.DefinePrim`` and the
    ``UsdGeom.Xformable`` op helpers recompose and notify per call, which at
    this scene's prim count is around five times slower for the same output.
    Two consequences to respect:

    * Nothing inside the block may read *composed* state -- that is what
      ``Usd.Stage.DefinePrim`` does, and calling it there throws. The parts
      library is authored through the ``Usd`` API before the block opens,
      where its fourteen prims cost nothing.
    * ``Sdf`` enforces no schema, so authoring an op stack onto a prim type
      that cannot carry one now fails silently rather than raising. See
      `NON_TRANSFORMABLE`.
"""

from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import math
import os
import pathlib
import threading
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from pxr import Gf, Sdf, Usd, UsdGeom, UsdPhysics, UsdShade, UsdSkel, Vt

FORMAT = 13
"""Document version this builder understands. See `crates/misina-lab/src/scene/doc.rs`."""

PARTS = "parts"
"""Name of the mesh library, a child of the scene root. Referenced by every
geometry prim. The root itself is named by the document: `/Boxes` for the
`Boxes` generator, and the stage's default prim."""

GEOM = "Geom"
"""Name of the `Mesh` inside a part. See the module docstring for why a part
wraps its mesh rather than being one."""

HEIGHT_FIELD = "newton:heightfield:resolution"
"""Marks the ground mesh, and the spacing a backend rasterizes it at.

The one part a scene has at most one of, so it is also how `ground.py` finds
the surface again without going by name."""

SKELETON = "Skeleton"
ANIMATION = "Animation"
"""Names of the `Skeleton` and `SkelAnimation` authored under a rod's skin."""

ALONG = "along"
"""The primvar a skin's mesh keeps its document's ``along`` in: per point,
where along the rod it is bound, in segments."""

SKIN_INFLUENCES = 3
"""Joints each point of a skin is bound to. See `skin_weights`."""

NON_TRANSFORMABLE = frozenset({"Scope"})
"""Prim types the generator emits that cannot carry an xform op stack.

Authoring goes through `Sdf`, which checks no schema, so this stands in for
the `UsdGeom.Xformable(prim)` test the `Usd` API used to make for free. It
lists the types the document can actually name, not every such type in USD --
extend it alongside the generator.
"""

_XFORM_OP_ORDER = Vt.TokenArray(["xformOp:translate", "xformOp:orient", "xformOp:scale"])

_UP_AXIS_TOKENS = {"X": UsdGeom.Tokens.x, "Y": UsdGeom.Tokens.y, "Z": UsdGeom.Tokens.z}

_ATTRIBUTE_TYPES = {
    bool: Sdf.ValueTypeNames.Bool,
    int: Sdf.ValueTypeNames.Int,
    float: Sdf.ValueTypeNames.Float,
    str: Sdf.ValueTypeNames.String,
    list: Sdf.ValueTypeNames.Float3,
}
"""A custom attribute's USD type, by the JSON type of its value: the document
carries no other tag. Looked up by exact `type`, so a `bool` is not taken for
the `int` it subclasses."""

_COLLISION_API = Sdf.TokenListOp.Create(prependedItems=["PhysicsCollisionAPI"])
"""What `UsdPhysics.CollisionAPI.Apply` writes, for the prims authored through
`Sdf` -- which enforces no schema and so has no `Apply` of its own."""

_CABLE_API = Sdf.TokenListOp.Create(
    prependedItems=[
        "PhysicsCurvesDeformableSimAPI",
        "PhysicsCollisionAPI",
        # Declared, not just authored: USD warns about a binding on a prim that
        # does not apply this.
        "MaterialBindingAPI",
    ]
)
"""Schemas that make a `BasisCurves` a simulated, collidable cable."""

_CABLE_MATERIAL_API = Sdf.TokenListOp.Create(prependedItems=["PhysicsCurvesDeformableMaterialAPI"])

CABLE_MATERIAL = "PhysicsMaterial"
"""Name of the physics material prim authored under every cable."""

MATERIAL = "Material"
"""Name of the visual material prim authored under every drawn prim."""

SHADER = "Shader"
"""Name of the `Shader` inside it."""

PRIMVAR_READER = "Primvar"
"""Name of the `UsdPrimvarReader_float3` beside the shader of a part coloured
per point and carrying no colour map."""

ST_READER = "St"
"""Name of the `UsdPrimvarReader_float2` reading `st`, which every texture of
a part with maps reads through."""

COLOR_TEXTURE = "ColorMap"
NORMAL_TEXTURE = "NormalMap"
"""Names of the `UsdUVTexture`s reading a part's colour map and normal map."""

TEXTURES = "textures"
"""Folder beside the stage file that the document's images are written to.
See the module docstring."""

_MAPS = ("color_map", "normal_map")
"""The keys a part names its images under."""

_Input = tuple[str, Sdf.ValueTypeName, Any]
"""A shader input's name without ``inputs:``, its type and its value."""

MDL_OPAQUE = ("OmniPBR.mdl", "OmniPBR")
MDL_TRANSLUCENT = ("OmniSurface.mdl", "OmniSurface")
"""The MDL module and sub-identifier behind an opaque and a translucent
surface. Named by bare relative path, which Kit resolves against its own MDL
search path -- an absolute one would pin the stage to one install."""

_BOLTED_POINTS = 2
"""Leading control points given no mass, which bolts the segment between them
down. See `_cable_point_masses`."""

CABLE_MATERIAL_ATTRS: dict[str, float] = {
    # Young's modulus of green wood, in Pa. The importer derives all four rod
    # stiffnesses -- stretch, shear, bend, twist -- from this, Poisson's ratio
    # and the cross-section, so it is the one knob that says how stiff a
    # flexible organ is. At a stem's radius it leaves a rod that stands up
    # under its own weight and folds out of a robot's way.
    "youngsModulus": 1.0e9,
    "poissonsRatio": 0.3,
    # Green wood is mostly water.
    "density": 800.0,
}
"""Cable material, in SI. Not on the scene document: these are tuning, and the
document carries scene facts.

Authored under the current AOUSD names. The unprefixed ones (`stretchStiffness`
and friends) are a deprecated revision that the importer reads as *structural*
values and warns about."""


def build_usd(doc: Mapping[str, Any], path: str) -> None:
    """Author `doc` as a USD stage at `path`, and its images in `TEXTURES`
    beside it.

    The extension decides the format: `.usd`/`.usdc` for the binary crate form
    (about a third the bytes and roughly 4x faster for USD to parse), `.usda`
    for text.

    Args:
        doc: A scene document, as produced by the Rust generator.
        path: Where to write the stage. Must not already exist.

    Raises:
        ValueError: If the document's format version or up axis is not
            understood, a part names an image the document does not carry,
            or an image is not base64.
    """
    stage = build_stage(doc, path)
    stage.GetRootLayer().Save()


def build_stage(doc: Mapping[str, Any], path: str) -> Usd.Stage:
    """The stage `build_usd` writes, before it is saved.

    Split out so tests can inspect a stage without touching the filesystem
    twice, and so a caller composing something larger can keep authoring.
    The document's images are written already, since the stage references
    them where they lie.
    """
    format_version = doc.get("format")
    if format_version != FORMAT:
        raise ValueError(f"scene document is format {format_version}, this builder speaks {FORMAT}")

    # Before anything is written: a stage file left behind would refuse the
    # next build at its path.
    up_axis = doc.get("up_axis", "Z")
    if up_axis not in _UP_AXIS_TOKENS:
        raise ValueError(f"unknown up axis {up_axis!r}")
    carried = {image["name"] for image in doc.get("images", ())}
    for part in doc.get("parts", ()):
        for image in filter(None, (part.get(key) for key in _MAPS)):
            if image not in carried:
                raise ValueError(
                    f"part {part['name']} names image {image!r}, which the document lacks"
                )

    root = f"/{doc['root']['name']}"
    library = f"{root}/{PARTS}"

    # Before the stage file too, for the same reason. An image written
    # already is named by its bytes, so it is the one the next build writes.
    images = _write_images(doc.get("images", ()), pathlib.Path(path).parent)
    stage = Usd.Stage.CreateNew(path)
    _author_stage_metadata(stage, doc)
    _author_parts(stage, library, doc.get("parts", ()), images)

    with Sdf.ChangeBlock():
        _author_node(stage.GetRootLayer(), library, doc["namespace"], root, doc["root"])
    stage.SetDefaultPrim(stage.GetPrimAtPath(root))
    return stage


# --- stage ----------------------------------------------------------


def _author_stage_metadata(stage: Usd.Stage, doc: Mapping[str, Any]) -> None:
    UsdGeom.SetStageUpAxis(stage, _UP_AXIS_TOKENS[doc.get("up_axis", "Z")])
    UsdGeom.SetStageMetersPerUnit(stage, float(doc.get("meters_per_unit", 1.0)))


# --- the parts library ----------------------------------------------


def _write_images(
    images: Iterable[Mapping[str, Any]], directory: pathlib.Path
) -> dict[str, list[_Input]]:
    """Write each of the document's images into `TEXTURES` under the stage's
    `directory`, named by its content and skipped where that file is already
    there, and give back, by its name, the `UsdUVTexture` inputs that read it:
    the file by relative path, and the wraps its ``repeat`` asks for."""
    folder = directory / TEXTURES
    textures = {}
    for image in images:
        # Strict: the lenient decoder drops what is not base64, and a broken
        # image would come out an empty file.
        try:
            png = base64.b64decode(image["png"], validate=True)
        except binascii.Error as error:
            raise ValueError(f"image {image['name']!r} is not base64") from error
        name = f"{hashlib.sha256(png).hexdigest()[:16]}.png"
        if not (folder / name).exists():
            folder.mkdir(parents=True, exist_ok=True)
            # Moved into place whole, so no reader ever opens a partial file.
            # Written under a name of this thread's own and opened plainly: a
            # `tempfile` is readable by its owner alone, and the stage beside
            # it is not.
            partial = folder / f"{name}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                partial.write_bytes(png)
                os.replace(partial, folder / name)
            except BaseException:
                partial.unlink(missing_ok=True)
                raise
        wrap_s, wrap_t = ("repeat" if repeat else "clamp" for repeat in image["repeat"])
        textures[image["name"]] = [
            ("file", Sdf.ValueTypeNames.Asset, Sdf.AssetPath(f"./{TEXTURES}/{name}")),
            ("wrapS", Sdf.ValueTypeNames.Token, wrap_s),
            ("wrapT", Sdf.ValueTypeNames.Token, wrap_t),
        ]
    return textures


def _author_parts(
    stage: Usd.Stage,
    library: str,
    parts: Iterable[Mapping[str, Any]],
    images: Mapping[str, list[_Input]],
) -> None:
    scope = stage.CreateClassPrim(library)
    scope.SetTypeName("Scope")
    for part in parts:
        _author_part(stage, library, part, images)


def _author_part(
    stage: Usd.Stage, library: str, part: Mapping[str, Any], images: Mapping[str, list[_Input]]
) -> UsdGeom.Mesh:
    points = [tuple(p) for p in part["points"]]
    indices = list(part["indices"])

    # An Xform wrapping the mesh, so that referencing it and marking the
    # reference instanceable puts the geometry in the prototype rather than
    # leaving a copy on every instance. See the module docstring.
    root = f"{library}/{part['name']}"
    UsdGeom.Xform.Define(stage, root)
    mesh = UsdGeom.Mesh.Define(stage, f"{root}/{GEOM}")
    mesh.CreatePointsAttr(Vt.Vec3fArray(points))
    mesh.CreateFaceVertexIndicesAttr(Vt.IntArray(indices))
    # Every face is a triangle, so the counts are implied by the index count
    # and are not transmitted.
    mesh.CreateFaceVertexCountsAttr(Vt.IntArray([3] * (len(indices) // 3)))
    mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)

    extent = _extent(points)
    if extent is not None:
        mesh.CreateExtentAttr(Vt.Vec3fArray(list(extent)))

    if part.get("double_sided"):
        mesh.CreateDoubleSidedAttr(True)

    if normals := part.get("normals"):
        mesh.CreateNormalsAttr(Vt.Vec3fArray([tuple(n) for n in normals]))
        mesh.SetNormalsInterpolation(UsdGeom.Tokens.vertex)

    if uvs := part.get("uvs"):
        primvar = UsdGeom.PrimvarsAPI(mesh).CreatePrimvar(
            "st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.vertex
        )
        # The document's v runs down an image, USD's t up it.
        primvar.Set(Vt.Vec2fArray([(u, 1.0 - v) for u, v in uvs]))

    if colors := part.get("colors"):
        color = mesh.CreateDisplayColorPrimvar(UsdGeom.Tokens.vertex)
        color.Set(Vt.Vec3fArray([tuple(c) for c in colors]))
    else:
        color = mesh.CreateDisplayColorPrimvar(UsdGeom.Tokens.constant)
        color.Set(Vt.Vec3fArray([tuple(part["display_color"])]))

    maps = {key: images[part[key]] for key in _MAPS if part.get(key)}

    # Inside the part, so the binding composes in through every reference to it.
    UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim())
    _author_material(stage.GetRootLayer().GetPrimAtPath(mesh.GetPath()), part, maps)

    if approximation := part.get("collision"):
        # The mesh is its own collider. Authored inside the part so it composes
        # in through the reference -- which the generator keeps
        # non-instanceable for exactly this reason.
        UsdPhysics.CollisionAPI.Apply(mesh.GetPrim())
        UsdPhysics.MeshCollisionAPI.Apply(mesh.GetPrim()).CreateApproximationAttr(approximation)

    if resolution := part.get("heightfield_resolution"):
        # Newton rasterizes this collider into a height field at this spacing.
        # Backends that read the triangles ignore the attribute.
        mesh.GetPrim().CreateAttribute(HEIGHT_FIELD, Sdf.ValueTypeNames.Float).Set(resolution)

    if along := part.get("along"):
        indices, weights = skin_weights(along)
        binding = UsdSkel.BindingAPI.Apply(mesh.GetPrim())
        binding.CreateJointIndicesPrimvar(False, SKIN_INFLUENCES).Set(Vt.IntArray(indices))
        binding.CreateJointWeightsPrimvar(False, SKIN_INFLUENCES).Set(Vt.FloatArray(weights))
        binding.CreateGeomBindTransformAttr(Gf.Matrix4d(1.0))
        UsdGeom.PrimvarsAPI(mesh).CreatePrimvar(
            ALONG, Sdf.ValueTypeNames.FloatArray, UsdGeom.Tokens.vertex
        ).Set(Vt.FloatArray(along))

    return mesh


def skin_weights(along: Sequence[float]) -> tuple[list[int], list[float]]:
    """Each of a skin's points' `SKIN_INFLUENCES` joints and their weights,
    flattened, by where `along` puts the point: a quadratic B-spline over the
    segment it lies on and the two either side of it, each joint's weight
    peaking at its segment's middle. The weights hand a point on from joint
    to joint smoothly, so the skin bends without a kink at any; a rigid tube
    per segment turns all at once at the joint. A joint past either end of
    the rod is its end one, and the rod has as many segments as the largest
    of `along`, rounded up."""
    count = max(1, math.ceil(max(along, default=0.0)))
    indices: list[int] = []
    weights: list[float] = []
    for at in along:
        joint = min(int(at), count - 1)
        u = at - joint
        indices += (max(joint - 1, 0), joint, min(joint + 1, count - 1))
        weights += ((1 - u) ** 2 / 2, 0.5 + u - u * u, u * u / 2)
    return indices, weights


def _extent(
    points: Sequence[tuple[float, float, float]],
) -> tuple[Gf.Vec3f, Gf.Vec3f] | None:
    """The corners of the axis-aligned bounding box, or None when empty."""
    if not points:
        return None
    lo = [min(p[axis] for p in points) for axis in range(3)]
    hi = [max(p[axis] for p in points) for axis in range(3)]
    return Gf.Vec3f(*lo), Gf.Vec3f(*hi)


# --- materials ------------------------------------------------------


def _author_material(
    spec: Sdf.PrimSpec, surface: Mapping[str, Any], maps: Mapping[str, list[_Input]]
) -> None:
    """Author a material describing `surface` beneath `spec`, and bind it.

    `maps` holds the texture inputs of its ``color_map`` and ``normal_map``,
    by those keys, for the ones it has. A surface with neither and without
    ``colors`` is MDL.

    Beneath rather than beside: a binding target outside the referenced prim
    is dropped by namespace mapping, so a material that does not travel with
    the prim it shades unbinds on every instance.

    The caller declares `MaterialBindingAPI` -- `Sdf` enforces no schema, and
    USD warns about a binding on a prim that does not apply it.
    """
    material = Sdf.PrimSpec(spec, MATERIAL, Sdf.SpecifierDef, "Material")
    if surface.get("colors") or maps:
        _author_preview_surface(material, surface, maps)
    else:
        _author_mdl_surface(material, surface)

    # Not custom: `MaterialBindingAPI` declares the relationship, and `Sdf`
    # defaults the other way because it checks no schema.
    binding = Sdf.RelationshipSpec(spec, "material:binding", custom=False)
    binding.targetPathList.explicitItems = [material.path]


def _author_mdl_surface(material: Sdf.PrimSpec, surface: Mapping[str, Any]) -> None:
    """An MDL shader in `material`, in the MDL render context only."""
    module, identifier, inputs = _mdl_shader(surface)
    shader = Sdf.PrimSpec(material, SHADER, Sdf.SpecifierDef, "Shader")
    for name, value_type, value in (
        ("info:implementationSource", Sdf.ValueTypeNames.Token, "sourceAsset"),
        ("info:mdl:sourceAsset", Sdf.ValueTypeNames.Asset, Sdf.AssetPath(module)),
        ("info:mdl:sourceAsset:subIdentifier", Sdf.ValueTypeNames.Token, identifier),
    ):
        Sdf.AttributeSpec(shader, name, value_type, Sdf.VariabilityUniform).default = value
    for name, value_type, value in inputs:
        Sdf.AttributeSpec(shader, f"inputs:{name}", value_type).default = value

    # The MDL render context only. A renderer that does not speak MDL resolves
    # no surface here and falls back to `displayColor`; authoring the universal
    # `outputs:surface` as well would take that fallback away.
    out = Sdf.AttributeSpec(shader, "outputs:out", Sdf.ValueTypeNames.Token)
    terminal = Sdf.AttributeSpec(material, "outputs:mdl:surface", Sdf.ValueTypeNames.Token)
    terminal.connectionPathList.explicitItems = [out.path]


def _author_preview_surface(
    material: Sdf.PrimSpec, surface: Mapping[str, Any], maps: Mapping[str, list[_Input]]
) -> None:
    """A `UsdPreviewSurface` in `material` whose diffuse colour is its colour
    map, else the mesh's per-vertex `displayColor`, else the constant display
    colour, and whose normal is its normal map where it has one. See the
    module docstring.

    `reflectance` becomes `ior` through the specular level's own definition:
    a reflectance `r` reflects `0.16 r^2` at normal incidence, so 0.5 is the
    4% of the default `ior` of 1.5.
    """
    color = Gf.Vec3f(*(float(c) for c in surface["display_color"]))
    shader = _shader(material, SHADER, "UsdPreviewSurface")
    diffuse = Sdf.AttributeSpec(shader, "inputs:diffuseColor", Sdf.ValueTypeNames.Color3f)
    if maps:
        reader = _shader(material, ST_READER, "UsdPrimvarReader_float2")
        Sdf.AttributeSpec(reader, "inputs:varname", Sdf.ValueTypeNames.String).default = "st"
        st = Sdf.AttributeSpec(reader, "outputs:result", Sdf.ValueTypeNames.Float2)

    if texture := maps.get("color_map"):
        rgb = _author_texture(
            material,
            COLOR_TEXTURE,
            st,
            [
                *texture,
                ("sourceColorSpace", Sdf.ValueTypeNames.Token, "sRGB"),
                ("fallback", Sdf.ValueTypeNames.Float4, Gf.Vec4f(*color, 1.0)),
            ],
        )
        diffuse.connectionPathList.explicitItems = [rgb.path]
    elif surface.get("colors"):
        reader = _shader(material, PRIMVAR_READER, "UsdPrimvarReader_float3")
        Sdf.AttributeSpec(
            reader, "inputs:varname", Sdf.ValueTypeNames.String
        ).default = "displayColor"
        result = Sdf.AttributeSpec(reader, "outputs:result", Sdf.ValueTypeNames.Float3)
        diffuse.connectionPathList.explicitItems = [result.path]
    else:
        diffuse.default = color

    if texture := maps.get("normal_map"):
        rgb = _author_texture(
            material,
            NORMAL_TEXTURE,
            st,
            [
                *texture,
                ("sourceColorSpace", Sdf.ValueTypeNames.Token, "raw"),
                # From a texel's [0, 1] onto a normal's [-1, 1].
                ("scale", Sdf.ValueTypeNames.Float4, Gf.Vec4f(2.0, 2.0, 2.0, 1.0)),
                ("bias", Sdf.ValueTypeNames.Float4, Gf.Vec4f(-1.0, -1.0, -1.0, 0.0)),
                # Kit hands a texture's fallback on as it is, without the
                # scale and bias, and takes this one for the surface's own
                # normal: a file that is missing leaves the surface flat.
                ("fallback", Sdf.ValueTypeNames.Float4, Gf.Vec4f(0.0, 0.0, 1.0, 1.0)),
            ],
        )
        normal = Sdf.AttributeSpec(shader, "inputs:normal", Sdf.ValueTypeNames.Normal3f)
        normal.connectionPathList.explicitItems = [rgb.path]

    # The square root of what it reflects at normal incidence.
    amplitude = 0.4 * float(surface["reflectance"])
    for name, value in (
        ("roughness", float(surface["roughness"])),
        ("metallic", 0.0),
        ("ior", (1.0 + amplitude) / (1.0 - amplitude)),
    ):
        Sdf.AttributeSpec(shader, f"inputs:{name}", Sdf.ValueTypeNames.Float).default = value
    out = Sdf.AttributeSpec(shader, "outputs:surface", Sdf.ValueTypeNames.Token)
    terminal = Sdf.AttributeSpec(material, "outputs:surface", Sdf.ValueTypeNames.Token)
    terminal.connectionPathList.explicitItems = [out.path]


def _shader(material: Sdf.PrimSpec, name: str, shader_id: str) -> Sdf.PrimSpec:
    """A `Shader` named `name` in `material`, implementing the node `shader_id`."""
    shader = Sdf.PrimSpec(material, name, Sdf.SpecifierDef, "Shader")
    Sdf.AttributeSpec(
        shader, "info:id", Sdf.ValueTypeNames.Token, Sdf.VariabilityUniform
    ).default = shader_id
    return shader


def _author_texture(
    material: Sdf.PrimSpec, name: str, st: Sdf.AttributeSpec, inputs: Iterable[_Input]
) -> Sdf.AttributeSpec:
    """A `UsdUVTexture` in `material` reading `st` with `inputs`, and its
    `outputs:rgb`."""
    texture = _shader(material, name, "UsdUVTexture")
    for input_name, value_type, value in inputs:
        Sdf.AttributeSpec(texture, f"inputs:{input_name}", value_type).default = value
    coordinates = Sdf.AttributeSpec(texture, "inputs:st", Sdf.ValueTypeNames.Float2)
    coordinates.connectionPathList.explicitItems = [st.path]
    return Sdf.AttributeSpec(texture, "outputs:rgb", Sdf.ValueTypeNames.Float3)


def _mdl_shader(
    surface: Mapping[str, Any],
) -> tuple[str, str, list[_Input]]:
    """The MDL module, sub-identifier and shader inputs for one surface.

    `roughness` and `reflectance` mean what they do in the document: perceptual
    roughness, and a specular level where 0.5 is the 4% an ordinary dielectric
    reflects. OmniPBR's `specular_level` is that scale exactly. OmniSurface
    instead weights a Fresnel lobe at its own IOR, so the level is doubled onto
    that weight -- same anchor, one lobe at 0.5 -- and saturates above it.
    """
    color = Gf.Vec3f(*(float(c) for c in surface["display_color"]))
    roughness = float(surface["roughness"])
    reflectance = float(surface["reflectance"])
    translucency = float(surface.get("translucency", 0.0))

    if not translucency:
        return (
            *MDL_OPAQUE,
            [
                ("diffuse_color_constant", Sdf.ValueTypeNames.Color3f, color),
                ("reflection_roughness_constant", Sdf.ValueTypeNames.Float, roughness),
                ("specular_level", Sdf.ValueTypeNames.Float, reflectance),
                # Nothing in a generated scene is a conductor, and OmniPBR's default
                # is already 0 -- authored so the value is on the prim rather
                # than in the reader's memory of the MDL.
                ("metallic_constant", Sdf.ValueTypeNames.Float, 0.0),
            ],
        )

    return (
        *MDL_TRANSLUCENT,
        [
            ("diffuse_reflection_color", Sdf.ValueTypeNames.Color3f, color),
            # OmniSurface dims the base to 0.8 by default; the document's
            # colour is the colour, as it is for an opaque part.
            ("diffuse_reflection_weight", Sdf.ValueTypeNames.Float, 1.0),
            ("specular_reflection_roughness", Sdf.ValueTypeNames.Float, roughness),
            ("specular_reflection_weight", Sdf.ValueTypeNames.Float, min(1.0, 2.0 * reflectance)),
            # A blade has no interior. Thin-walled makes the subsurface term a
            # flipped diffuse lobe instead of a volume -- what a leaf lit from
            # behind looks like, at a fraction of the cost.
            ("thin_walled", Sdf.ValueTypeNames.Bool, True),
            ("enable_diffuse_transmission", Sdf.ValueTypeNames.Bool, True),
            ("subsurface_weight", Sdf.ValueTypeNames.Float, translucency),
            # What the transmitted light is tinted by, which is why a backlit
            # leaf reads green rather than black.
            ("subsurface_transmission_color", Sdf.ValueTypeNames.Color3f, color),
        ],
    )


# --- the prim tree --------------------------------------------------


def _author_node(
    layer: Sdf.Layer, library: str, namespace: str, path: str, node: Mapping[str, Any]
) -> None:
    spec = Sdf.CreatePrimInLayer(layer, path)
    # `CreatePrimInLayer` leaves an `over`, and authors ancestors as overs too
    # -- harmless here, since a node is always authored before its children.
    spec.specifier = Sdf.SpecifierDef

    reference = node.get("reference")
    if reference is not None:
        # Typeless: the referenced Mesh supplies the type, and a local opinion
        # would win over it. See the module docstring.
        spec.referenceList.prependedItems = [Sdf.Reference(primPath=_part_path(library, reference))]
        if node.get("instanceable"):
            spec.instanceable = True
    else:
        spec.typeName = node.get("type_name", "Xform")

    if xform := node.get("xform"):
        if spec.typeName in NON_TRANSFORMABLE:
            raise ValueError(f"{path} is not transformable but carries a transform")
        _author_xform(spec, xform)

    if collider := node.get("collider"):
        _author_collider(spec, collider)

    if cable := node.get("cable"):
        _author_cable(spec, cable)

    if skin := node.get("skin"):
        _author_skin(layer, spec, skin, node.get("children", ()))

    # On this spec even when it is an instance; see the module docstring.
    for name, value in node.get("attributes", {}).items():
        _author_attribute(spec, f"{namespace}:{name}", value)

    for child in node.get("children", ()):
        _author_node(layer, library, namespace, f"{path}/{child['name']}", child)


@functools.cache
def _part_path(library: str, name: str) -> Sdf.Path:
    """The library path a part of this name lives at.

    Cached because every one of the scene's prims references one of a handful
    of parts, and parsing the same path back out of a string each time is a
    measurable slice of authoring a large scene.
    """
    return Sdf.Path(f"{library}/{name}")


def _author_attribute(spec: Sdf.PrimSpec, name: str, value: Any) -> None:
    """One custom attribute, typed by its JSON value. See `_ATTRIBUTE_TYPES`."""
    value_type = _ATTRIBUTE_TYPES.get(type(value))
    if value_type is None:
        raise ValueError(f"{spec.path}.{name} is a {type(value).__name__}, which has no USD type")
    attribute = Sdf.AttributeSpec(spec, name, value_type, declaresCustom=True)
    attribute.default = Gf.Vec3f(*value) if isinstance(value, list) else value


def _author_xform(spec: Sdf.PrimSpec, xform: Mapping[str, Any]) -> None:
    """The translate / orient / scale op stack, in that order.

    Float precision throughout, matching the f32 the document carries -- a
    double-precision op would only pad the values back out with zeroes.
    """
    # The document is xyzw (Bevy's `Quat` layout); Gf.Quatf takes the real
    # part first.
    x, y, z, w = xform["orient"]
    for name, value_type, value in (
        ("xformOp:translate", Sdf.ValueTypeNames.Float3, Gf.Vec3f(*xform["translate"])),
        ("xformOp:orient", Sdf.ValueTypeNames.Quatf, Gf.Quatf(w, Gf.Vec3f(x, y, z))),
        ("xformOp:scale", Sdf.ValueTypeNames.Float3, Gf.Vec3f(*xform["scale"])),
    ):
        Sdf.AttributeSpec(spec, name, value_type).default = value

    # Uniform, as `UsdGeom.Xformable` authors it: the op stack is a fact about
    # the prim, not something that varies over time.
    Sdf.AttributeSpec(
        spec, "xformOpOrder", Sdf.ValueTypeNames.TokenArray, Sdf.VariabilityUniform
    ).default = _XFORM_OP_ORDER


def _author_collider(spec: Sdf.PrimSpec, collider: Mapping[str, Any]) -> None:
    """A capsule collision proxy: the shape, and the schema that makes it one.

    The prim's ``axis`` is left unauthored -- USD's default is already the
    ``+Z`` the document builds capsules about. ``height`` measures the
    cylindrical section alone, so the capsule reaches ``height / 2 + radius``
    either side of its origin, which is what ``extent`` bounds.

    ``purpose = "guide"`` keeps it out of a render without hiding it from
    physics, which reads collision independently of purpose.
    """
    radius = float(collider["radius"])
    height = float(collider["height"])
    reach = height / 2.0 + radius
    for name, value_type, value in (
        ("radius", Sdf.ValueTypeNames.Double, radius),
        ("height", Sdf.ValueTypeNames.Double, height),
        (
            "extent",
            Sdf.ValueTypeNames.Float3Array,
            Vt.Vec3fArray([Gf.Vec3f(-radius, -radius, -reach), Gf.Vec3f(radius, radius, reach)]),
        ),
    ):
        Sdf.AttributeSpec(spec, name, value_type).default = value

    # Uniform, as the schema declares it: what a prim is for does not vary
    # over time.
    Sdf.AttributeSpec(
        spec, "purpose", Sdf.ValueTypeNames.Token, Sdf.VariabilityUniform
    ).default = UsdGeom.Tokens.guide

    spec.SetInfo("apiSchemas", _COLLISION_API)


def _author_skin(
    layer: Sdf.Layer,
    spec: Sdf.PrimSpec,
    skin: Mapping[str, Any],
    children: Iterable[Mapping[str, Any]],
) -> None:
    """The skeleton under a rod's ``SkelRoot``, its animation at the rest
    pose, and the binding of every mesh referenced below it. See the module
    docstring."""
    joints = Vt.TokenArray(skin["joints"])
    translations, rotations, binds = [], [], []
    for bind in skin["binds"]:
        x, y, z, w = bind["orient"]
        translations.append(Gf.Vec3f(*bind["translate"]))
        rotations.append(Gf.Quatf(w, Gf.Vec3f(x, y, z)))
        binds.append(
            Gf.Matrix4d(1.0)
            .SetRotate(Gf.Quatd(w, x, y, z))
            .SetTranslateOnly(Gf.Vec3d(*bind["translate"]))
        )

    skeleton = Sdf.PrimSpec(spec, SKELETON, Sdf.SpecifierDef, "Skeleton")
    animation = Sdf.PrimSpec(spec, ANIMATION, Sdf.SpecifierDef, "SkelAnimation")
    skeleton.SetInfo("apiSchemas", Sdf.TokenListOp.Create(prependedItems=["SkelBindingAPI"]))
    for owner, name, value_type, value in (
        (skeleton, "joints", Sdf.ValueTypeNames.TokenArray, joints),
        (skeleton, "bindTransforms", Sdf.ValueTypeNames.Matrix4dArray, Vt.Matrix4dArray(binds)),
        (skeleton, "restTransforms", Sdf.ValueTypeNames.Matrix4dArray, Vt.Matrix4dArray(binds)),
        (animation, "joints", Sdf.ValueTypeNames.TokenArray, joints),
    ):
        Sdf.AttributeSpec(owner, name, value_type, Sdf.VariabilityUniform).default = value
    for name, value_type, value in (
        ("translations", Sdf.ValueTypeNames.Float3Array, Vt.Vec3fArray(translations)),
        ("rotations", Sdf.ValueTypeNames.QuatfArray, Vt.QuatfArray(rotations)),
        ("scales", Sdf.ValueTypeNames.Half3Array, Vt.Vec3hArray([Gf.Vec3h(1.0)] * len(binds))),
    ):
        Sdf.AttributeSpec(animation, name, value_type).default = value
    Sdf.RelationshipSpec(
        skeleton, "skel:animationSource", custom=False
    ).targetPathList.explicitItems = [animation.path]

    for child in children:
        if child.get("reference") is not None:
            mesh = Sdf.CreatePrimInLayer(layer, spec.path.AppendPath(f"{child['name']}/{GEOM}"))
            Sdf.RelationshipSpec(
                mesh, "skel:skeleton", custom=False
            ).targetPathList.explicitItems = [skeleton.path]


def _author_cable(spec: Sdf.PrimSpec, cable: Mapping[str, Any]) -> None:
    """A deformable curve and the material it bends by.

    Simulated but never drawn: ``purpose = "guide"`` keeps it out of a render
    the same way it keeps a collision capsule out of one. A ``BasisCurves``
    whose points move every frame renders with a visible glitch under Kit's RTX
    delegate, so a flexible organ is drawn by a mesh on each of the rod segments
    the importer drives instead.

    ``widths`` and ``displayColor`` are authored anyway, so the curve shows the
    organ's taper and colour when guides are turned on: as a ribbon facing
    each segment's +Y, since a curve with normals is imaged as one, not as a
    tube. The importer reads neither, so the taper is authored a second time,
    as the rod's ``physics:thicknesses``.

    What holds the curve in place is ``physics:masses``; see
    `_cable_point_masses`.
    """
    points = Vt.Vec3fArray([tuple(p) for p in cable["points"]])
    widths = Vt.FloatArray([float(w) for w in cable["widths"]])
    for name, value_type, value in (
        ("points", Sdf.ValueTypeNames.Point3fArray, points),
        # One curve per prim: the importer builds a rod per curve, and a
        # multi-curve prim would weld into a single articulation.
        ("curveVertexCounts", Sdf.ValueTypeNames.IntArray, Vt.IntArray([len(points)])),
        # A curve is drawn as wide as its widths round its centerline, so the
        # box has to clear the widths as well as the points -- which is what
        # `ComputeExtent` adds and a box around the points alone does not.
        (
            "extent",
            Sdf.ValueTypeNames.Float3Array,
            UsdGeom.BasisCurves.ComputeExtent(points, widths),
        ),
    ):
        Sdf.AttributeSpec(spec, name, value_type).default = value

    # One width per point -- the taper -- which is what `vertex` says. It is
    # *metadata* on the attribute; a sibling `widths:interpolation` attribute is
    # ignored, and the default happens to be `vertex` anyway, so a mistake here
    # is invisible until the count disagrees.
    taper = Sdf.AttributeSpec(spec, "widths", Sdf.ValueTypeNames.FloatArray)
    taper.default = widths
    taper.SetInfo("interpolation", UsdGeom.Tokens.vertex)

    # One normal per point, the frame each segment's body is built in; see the
    # module docstring. Per point, as the importer requires.
    normals = Sdf.AttributeSpec(spec, "normals", Sdf.ValueTypeNames.Normal3fArray)
    normals.default = Vt.Vec3fArray([tuple(n) for n in cable["normals"]])
    normals.SetInfo("interpolation", UsdGeom.Tokens.vertex)

    # One colour for the whole curve, and one material, both carrying the
    # surface of the mesh this curve stands in for -- a rod drawn beside a
    # rigid stem of the same kind must not shade differently from it.
    color = Sdf.AttributeSpec(spec, "primvars:displayColor", Sdf.ValueTypeNames.Color3fArray)
    color.default = Vt.Vec3fArray([tuple(cable["display_color"])])
    color.SetInfo("interpolation", UsdGeom.Tokens.constant)
    _author_material(spec, cable, {})

    # Uniform, as `UsdGeom.BasisCurves` declares them. Only a linear,
    # non-periodic curve imports as a cable; anything else is skipped. The
    # `guide` purpose is uniform for the same reason it is on a collider: what
    # a prim is for does not vary over time.
    for name, value in (
        ("type", UsdGeom.Tokens.linear),
        ("wrap", UsdGeom.Tokens.nonperiodic),
        ("purpose", UsdGeom.Tokens.guide),
    ):
        Sdf.AttributeSpec(
            spec, name, Sdf.ValueTypeNames.Token, Sdf.VariabilityUniform
        ).default = value

    spec.SetInfo("apiSchemas", _CABLE_API)
    Sdf.AttributeSpec(spec, "physics:collisionEnabled", Sdf.ValueTypeNames.Bool).default = True

    material = Sdf.PrimSpec(spec, CABLE_MATERIAL, Sdf.SpecifierDef, "Material")
    material.SetInfo("apiSchemas", _CABLE_MATERIAL_API)
    for name, value in CABLE_MATERIAL_ATTRS.items():
        Sdf.AttributeSpec(material, f"physics:{name}", Sdf.ValueTypeNames.Float).default = value
    # Bound rather than merely authored: the importer reads the stiffnesses off
    # the *bound* material and silently uses its own defaults without this.
    Sdf.RelationshipSpec(
        spec, "material:binding:physics", custom=False
    ).targetPathList.explicitItems = [material.path]

    # One diameter per point: the drawn taper, which sizes every capsule and
    # every joint's stiffness. See the module docstring.
    Sdf.AttributeSpec(spec, "physics:thicknesses", Sdf.ValueTypeNames.FloatArray).default = widths
    Sdf.AttributeSpec(
        spec, "physics:thicknesses:elementType", Sdf.ValueTypeNames.Token, Sdf.VariabilityUniform
    ).default = "point"
    Sdf.AttributeSpec(
        spec, "physics:masses", Sdf.ValueTypeNames.FloatArray
    ).default = Vt.FloatArray(_cable_point_masses(points, widths, cable.get("loads", ())))


def _cable_point_masses(
    points: Sequence[tuple[float, float, float]],
    widths: Sequence[float],
    loads: Sequence[float] = (),
) -> list[float]:
    """Per-point masses that bolt a cable's first segment down and weigh the rest.

    Authoring these is the whole of the anchor. A control point is a junction
    rather than a body -- the importer splits each point's mass between the two
    segments it joins, and gives an end point's to its one segment -- so
    zeroing the first two leaves the first segment massless, which Newton
    simulates as **static**: fixed in position *and* in orientation, the way a
    stem is held where it leaves the wood.

    The schema's own anchor, a ``PhysicsAttachment``, is the worse tool here. It
    lowers only to *ball* joints, so one pins a position and leaves the curve
    pivoting about it, and two are needed to hold a direction. They are also
    compliant: past roughly 1e10 Pa a stiff rod overpowers them and the base
    swings free again. A massless body has no such ceiling, and costs no prim.

    The array must stay untyped. With ``physics:masses:elementType`` authored
    the importer refuses a zero, drops the whole array, and the first segment
    falls with the rest.

    Authored masses replace the ones the importer derives from the taper, so
    every other point carries its own: the density times the cross-section at
    the point, over half of each segment it joins. On evenly spaced points that
    lumps back to about each segment's own mass. The second segment is the one
    exception, left at half weight because the point below it is one of the
    zeroed pair -- an edge effect on the segment next to a rigid one.

    A point's load, the mass of whatever hangs from it, is added to its own;
    one on the zeroed pair weighs on the wood, and stays off the rod.
    """
    spans = [math.dist(a, b) for a, b in zip(points, points[1:])]
    density = CABLE_MATERIAL_ATTRS["density"]
    return [
        0.0
        if index < _BOLTED_POINTS
        else density
        * math.pi
        * (width / 2.0) ** 2
        * 0.5
        * ((spans[index - 1] if index else 0.0) + (spans[index] if index < len(spans) else 0.0))
        + (loads[index] if loads else 0.0)
        for index, width in enumerate(widths)
    ]
