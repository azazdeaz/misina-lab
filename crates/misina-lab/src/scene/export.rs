//! Walking the scene graph into a [`SceneDoc`].
//!
//! One pass over every named entity, then a recursion down `Children` from the
//! [`UsdRoot`]. Entities without a [`Name`] have no prim path and are skipped,
//! along with everything below them — which is what keeps the viewer's camera,
//! lights and UI out of the export without any of them having to opt out.

use anyhow::{anyhow, bail};
use bevy::mesh::{PrimitiveTopology, VertexAttributeValues};
use bevy::prelude::*;
use std::collections::{BTreeMap, HashMap, HashSet};

use super::doc::{self, Capsule, FORMAT, ImageEntry, Node, PartEntry, SceneDoc, Xform};
use super::{
    ATTRIBUTE_ALONG, Cable, Collider, Part, Prototypes, Skin, UsdAttributes, UsdReference, UsdRoot,
    UsdType, maps,
};

/// The scene's coordinate convention. Authored natively rather than corrected
/// downstream: `upAxis` and `metersPerUnit` are root-layer-only stage metadata
/// that does not compose through references, and USD defaults to Y-up when
/// `upAxis` is unauthored, so an unset one is not neutral but wrong.
const UP_AXIS: &str = "Z";
const METERS_PER_UNIT: f64 = 1.0;

/// Builds the export document from the current world.
///
/// Takes `&mut World` because it queries several component combinations and
/// reads two resources; nothing is mutated. Both entry points call it from an
/// exclusive context — the headless generator after its single `update()`, and
/// the viewer's save key.
pub fn scene_doc(world: &mut World) -> anyhow::Result<SceneDoc> {
    let (parts, images) = part_entries(world)?;
    let unique: HashSet<&str> = parts
        .iter()
        .filter(|part| part.collision.is_some() || part.along.is_some())
        .map(|part| part.name.as_str())
        .collect();
    let (root, namespace) = root_entity(world)?;
    let prims = collect_prims(world);
    let root_node = build_node(root, &prims, &unique)?
        .ok_or_else(|| anyhow!("the `UsdRoot` entity has no `Name`, so it has no prim path"))?;

    Ok(SceneDoc {
        format: FORMAT,
        up_axis: UP_AXIS.to_string(),
        meters_per_unit: METERS_PER_UNIT,
        namespace: namespace.to_string(),
        images,
        parts,
        root: root_node,
    })
}

/// Serializes the document the way the Python builder expects to receive it.
pub fn scene_json(world: &mut World) -> anyhow::Result<String> {
    Ok(serde_json::to_string(&scene_doc(world)?)?)
}

fn root_entity(world: &mut World) -> anyhow::Result<(Entity, &'static str)> {
    let mut query = world.query::<(Entity, &UsdRoot)>();
    let mut found = query.iter(world);
    let root = found
        .next()
        .ok_or_else(|| anyhow!("no `UsdRoot` entity — nothing to export"))?;
    if found.next().is_some() {
        bail!("more than one `UsdRoot` entity; the export needs a single scene root");
    }
    Ok((root.0, root.1.namespace))
}

// ─── The mesh library ───────────────────────────────────────────────

/// The library's parts, and the images their materials read, each once
/// however many parts read it.
fn part_entries(world: &World) -> anyhow::Result<(Vec<PartEntry>, Vec<ImageEntry>)> {
    let prototypes = world.resource::<Prototypes>();
    let meshes = world.resource::<Assets<Mesh>>();
    let stored = world.get_resource::<Assets<Image>>();
    let mut images = Vec::new();
    let mut named: HashMap<AssetId<Image>, String> = HashMap::new();
    // The name of the image `part` reads as its `role`, entered on first use.
    let mut image = |part: &str, role: &str, handle: &Option<Handle<Image>>| {
        let Some(handle) = handle else {
            return Ok(None);
        };
        if let Some(name) = named.get(&handle.id()) {
            return Ok(Some(name.clone()));
        }
        let pixels = stored
            .and_then(|stored| stored.get(handle))
            .ok_or_else(|| {
                anyhow!("part `{part}` points at an image that is not in `Assets<Image>`")
            })?;
        let name = format!("{part}_{role}");
        images.push(maps::entry(&name, pixels)?);
        named.insert(handle.id(), name.clone());
        anyhow::Ok(Some(name))
    };

    // `Prototypes` iterates in name order, so the library — and with it the
    // whole document — comes out identical across runs without a sort.
    let parts = prototypes
        .iter()
        .map(|(name, part)| {
            let mesh = meshes.get(&part.mesh).ok_or_else(|| {
                anyhow!("part `{name}` points at a mesh that is not in `Assets<Mesh>`")
            })?;
            let mut entry = part_entry(name, mesh, part)?;
            entry.color_map = image(name, "color", &part.color_map)?;
            entry.normal_map = image(name, "normal", &part.normal_map)?;
            if entry.uvs.is_none() && (entry.color_map.is_some() || entry.normal_map.is_some()) {
                bail!(
                    "part `{name}` has an image to read and no texture coordinates to read it by"
                );
            }
            Ok(entry)
        })
        .collect::<anyhow::Result<_>>()?;
    Ok((parts, images))
}

fn part_entry(name: &str, mesh: &Mesh, part: &Part) -> anyhow::Result<PartEntry> {
    if mesh.primitive_topology() != PrimitiveTopology::TriangleList {
        bail!(
            "part `{name}` is {:?}, and the document carries triangle lists only",
            mesh.primitive_topology()
        );
    }

    let points = mesh
        .attribute(Mesh::ATTRIBUTE_POSITION)
        .and_then(VertexAttributeValues::as_float3)
        .ok_or_else(|| anyhow!("part `{name}` has no float3 positions"))?
        .to_vec();

    // Both index widths, because a small mesh built through Bevy's own
    // primitives may come back `U16` while a generated one is `U32`.
    let indices: Vec<u32> = mesh
        .indices()
        .ok_or_else(|| anyhow!("part `{name}` is not indexed"))?
        .iter()
        .map(|i| i as u32)
        .collect();
    if !indices.len().is_multiple_of(3) {
        bail!(
            "part `{name}` has {} indices, which is not a whole number of triangles",
            indices.len()
        );
    }
    if let Some(out) = indices.iter().find(|i| **i as usize >= points.len()) {
        bail!(
            "part `{name}` indexes point {out}, past the {} it has",
            points.len()
        );
    }

    let normals = mesh
        .attribute(Mesh::ATTRIBUTE_NORMAL)
        .and_then(VertexAttributeValues::as_float3)
        .map(<[[f32; 3]]>::to_vec);

    let uvs = match mesh.attribute(Mesh::ATTRIBUTE_UV_0) {
        Some(VertexAttributeValues::Float32x2(uvs)) => Some(uvs.clone()),
        _ => None,
    };

    // Bevy draws a vertex colour times the material's, so the document carries
    // the product, which is what the viewer shows.
    let colors = match mesh.attribute(Mesh::ATTRIBUTE_COLOR) {
        Some(VertexAttributeValues::Float32x4(colors)) => Some(
            colors
                .iter()
                .map(|c| [0, 1, 2].map(|i| c[i] * part.color[i]))
                .collect(),
        ),
        _ => None,
    };

    let along = match mesh.attribute(ATTRIBUTE_ALONG) {
        Some(VertexAttributeValues::Float32(along)) => Some(along.clone()),
        _ => None,
    };

    Ok(PartEntry {
        name: name.to_string(),
        points,
        indices,
        normals,
        uvs,
        display_color: part.color,
        colors,
        color_map: None,
        normal_map: None,
        roughness: part.roughness,
        reflectance: part.reflectance,
        translucency: part.translucency,
        double_sided: part.double_sided,
        collision: part.collision.map(str::to_string),
        heightfield_resolution: part.heightfield_resolution,
        along,
    })
}

// ─── The prim tree ──────────────────────────────────────────────────

/// One entity's worth of prim, before its children have been resolved.
struct Prim {
    name: String,
    type_name: String,
    xform: Option<Xform>,
    reference: Option<String>,
    collider: Option<Capsule>,
    cable: Option<doc::Cable>,
    skin: Option<doc::Skin>,
    attributes: BTreeMap<String, doc::AttributeValue>,
    children: Vec<Entity>,
}

fn collect_prims(world: &mut World) -> HashMap<Entity, Prim> {
    let mut query = world.query::<(
        Entity,
        &Name,
        Option<&Transform>,
        Option<&UsdType>,
        Option<&UsdReference>,
        Option<&Collider>,
        Option<&Cable>,
        Option<&Skin>,
        Option<&UsdAttributes>,
        Option<&Children>,
    )>();

    query
        .iter(world)
        .map(
            |(
                entity,
                name,
                transform,
                prim_type,
                reference,
                collider,
                cable,
                skin,
                attributes,
                children,
            )| {
                let prim = Prim {
                    name: name.as_str().to_string(),
                    type_name: prim_type.map_or("Xform", |t| t.0).to_string(),
                    xform: transform.and_then(xform_of),
                    reference: reference.map(|r| r.0.clone()),
                    collider: collider.map(|c| c.0),
                    cable: cable.map(|c| c.0.clone()),
                    skin: skin.map(|s| s.0.clone()),
                    attributes: attributes.map(|a| a.0.clone()).unwrap_or_default(),
                    children: children.map(|c| c.to_vec()).unwrap_or_default(),
                };
                (entity, prim)
            },
        )
        .collect()
}

/// The op stack for a transform, or `None` when there is nothing to author.
///
/// Exact comparison against the identity rather than an epsilon: an entity
/// that never placed itself holds exactly `Transform::IDENTITY`, and one that
/// did should author what it computed even when the result rounds to nothing.
fn xform_of(transform: &Transform) -> Option<Xform> {
    (*transform != Transform::IDENTITY).then(|| Xform {
        translate: transform.translation.to_array(),
        // `Quat::to_array` is xyzw, which is the order the document declares.
        orient: transform.rotation.to_array(),
        scale: transform.scale.to_array(),
    })
}

/// One entity's prim and everything below it. `unique` names the parts no
/// reference to may be instanced: a collider of its own, or a skin.
fn build_node(
    entity: Entity,
    prims: &HashMap<Entity, Prim>,
    unique: &HashSet<&str>,
) -> anyhow::Result<Option<Node>> {
    let Some(prim) = prims.get(&entity) else {
        // Unnamed: no prim path, so neither it nor its subtree is exported.
        return Ok(None);
    };

    let mut children: Vec<Node> = prim
        .children
        .iter()
        .filter_map(|child| build_node(*child, prims, unique).transpose())
        .collect::<anyhow::Result<_>>()?;
    // In name order rather than spawn order: a layer that rebuilds itself
    // respawns its subtree after its siblings, and a document keyed on its
    // bytes must not move a prim for that. Sibling names are unique, so the
    // order is total.
    children.sort_by(|a, b| a.name.cmp(&b.name));

    // The invariant `instanceable` rests on. An instanceable prim's
    // descendants are not addressable, so a referencing prim that grew
    // children would silently lose them — enforced here rather than left to
    // whoever spawns the next organ to remember.
    if prim.reference.is_some() && !children.is_empty() {
        bail!(
            "prim `{}` both references `{}` and has {} children; geometry prims \
             must be leaves",
            prim.name,
            prim.reference.as_deref().unwrap_or_default(),
            children.len()
        );
    }

    Ok(Some(Node {
        name: prim.name.clone(),
        type_name: prim.type_name.clone(),
        xform: prim.xform,
        // A part that is its own collider is referenced non-instanceable: the
        // collision schema lives inside the part, and inside a prototype it
        // would be reachable only through an instance proxy. It costs nothing
        // — the ground is the only such part, and it has one instance. A skin
        // is too, since each one deforms on its own.
        instanceable: prim
            .reference
            .as_deref()
            .is_some_and(|name| !unique.contains(name)),
        reference: prim.reference.clone(),
        collider: prim.collider,
        cable: prim.cable.clone(),
        skin: prim.skin.clone(),
        attributes: prim.attributes.clone(),
        children,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scene::capsule;
    use bevy::mesh::Indices;

    /// A world with the resources the exporter reads and a single named root.
    fn world() -> World {
        let mut world = World::new();
        world.insert_resource(Prototypes::default());
        world.insert_resource(Assets::<Mesh>::default());
        world
    }

    fn triangle() -> Mesh {
        Mesh::new(
            PrimitiveTopology::TriangleList,
            bevy::asset::RenderAssetUsages::default(),
        )
        .with_inserted_attribute(
            Mesh::ATTRIBUTE_POSITION,
            vec![[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
        )
        .with_inserted_indices(Indices::U32(vec![0, 1, 2]))
    }

    /// Registers `triangle()` as one part and returns its name.
    fn add_part(world: &mut World, prefix: &str, index: usize) -> String {
        let handle = world.resource_mut::<Assets<Mesh>>().add(triangle());
        world.resource_mut::<Prototypes>().insert(
            prefix,
            index,
            Part {
                mesh: handle,
                color: [0.1, 0.2, 0.3],
                roughness: 0.9,
                reflectance: 0.5,
                translucency: 0.0,
                thickness: 0.0,
                double_sided: true,
                collision: None,
                heightfield_resolution: None,
                color_map: None,
                normal_map: None,
            },
        )
    }

    fn root(world: &mut World) -> Entity {
        world
            .spawn((
                UsdRoot {
                    namespace: "boxlab",
                },
                Name::new("Scene"),
            ))
            .id()
    }

    #[test]
    fn the_root_becomes_the_documents_root_prim() {
        let mut world = world();
        root(&mut world);

        let doc = scene_doc(&mut world).unwrap();
        assert_eq!(doc.root.name, "Scene");
        assert_eq!(doc.root.type_name, "Xform");
        assert_eq!(doc.up_axis, "Z");
        assert!(
            doc.root.xform.is_none(),
            "an identity transform is not authored"
        );
    }

    #[test]
    fn the_hierarchy_becomes_the_prim_tree() {
        let mut world = world();
        let root = root(&mut world);
        let row = world
            .spawn((Name::new("Row_00"), UsdType("Scope"), ChildOf(root)))
            .id();
        world.spawn((
            Name::new("Plant_000"),
            Transform::from_xyz(1.0, 2.0, 3.0),
            ChildOf(row),
        ));

        let doc = scene_doc(&mut world).unwrap();
        let row = &doc.root.children[0];
        assert_eq!(
            (row.name.as_str(), row.type_name.as_str()),
            ("Row_00", "Scope")
        );

        let plant = &row.children[0];
        assert_eq!(plant.name, "Plant_000");
        assert_eq!(plant.xform.unwrap().translate, [1.0, 2.0, 3.0]);
    }

    /// A referencing prim is the geometry, so it is what carries
    /// `instanceable` — and that is what makes tens of thousands of them
    /// affordable.
    #[test]
    fn a_referencing_prim_is_instanceable_and_carries_no_points() {
        let mut world = world();
        let root = root(&mut world);
        let name = add_part(&mut world, "Leaf", 2);
        world.spawn((Name::new("Leaf_00"), UsdReference(name), ChildOf(root)));

        let doc = scene_doc(&mut world).unwrap();
        let leaf = &doc.root.children[0];
        assert_eq!(leaf.reference.as_deref(), Some("Leaf_2"));
        assert!(leaf.instanceable);
        assert!(leaf.children.is_empty());

        assert_eq!(doc.parts.len(), 1);
        assert_eq!(doc.parts[0].points.len(), 3);
        assert_eq!(doc.parts[0].indices, [0, 1, 2]);
        assert!(doc.parts[0].double_sided);
        assert!(doc.parts[0].colors.is_none());
    }

    /// A skin's part carries where each of its points is bound, a reference
    /// to it is never instanced, and the `SkelRoot` holding it carries the
    /// skeleton: a joint per segment, bound at the segment's rest frame.
    #[test]
    fn a_skin_is_bound_where_its_points_lie_and_never_instanced() {
        let mut world = world();
        let root = root(&mut world);
        let name = add_part(&mut world, "Skin", 0);
        let mesh = world
            .resource::<Prototypes>()
            .get(&name)
            .unwrap()
            .mesh
            .clone();
        world
            .resource_mut::<Assets<Mesh>>()
            .get_mut(&mesh)
            .unwrap()
            .insert_attribute(ATTRIBUTE_ALONG, vec![0.0, 0.5, 1.0]);
        let skin = crate::scene::Geometry {
            reference: UsdReference(name),
            mesh: Mesh3d(mesh),
            material: MeshMaterial3d(Handle::default()),
        };
        let frame = Transform::from_xyz(0.0, 0.0, 0.05);
        super::super::spawn_skin(&mut world.commands().entity(root), &[frame], &skin);
        world.flush();

        let doc = scene_doc(&mut world).unwrap();
        assert_eq!(doc.parts[0].along.as_deref(), Some(&[0.0, 0.5, 1.0][..]));
        let node = &doc.root.children[0];
        assert_eq!(
            (node.name.as_str(), node.type_name.as_str()),
            ("Skin", "SkelRoot")
        );
        let bound = node.skin.as_ref().unwrap();
        assert_eq!(bound.joints, ["Cable_edge_body_0"]);
        assert_eq!(bound.binds[0].translate, [0.0, 0.0, 0.05]);
        assert!(!node.children[0].instanceable);
    }

    /// A mesh's vertex colours reach the document as the viewer draws them:
    /// times the part's own colour.
    #[test]
    fn vertex_colors_are_carried_times_the_parts_color() {
        let mut world = world();
        root(&mut world);
        let name = add_part(&mut world, "Leaf", 0);
        let handle = world
            .resource::<Prototypes>()
            .get(&name)
            .unwrap()
            .mesh
            .clone();
        world
            .resource_mut::<Assets<Mesh>>()
            .get_mut(&handle)
            .unwrap()
            .insert_attribute(
                Mesh::ATTRIBUTE_COLOR,
                vec![[1.0, 1.0, 1.0, 1.0], [0.5, 0.5, 0.5, 1.0], [0.0; 4]],
            );

        let colors = scene_doc(&mut world).unwrap().parts[0].colors.clone();
        assert_eq!(
            colors,
            Some(vec![[0.1, 0.2, 0.3], [0.05, 0.1, 0.15], [0.0; 3]])
        );
    }

    /// `count` parts whose colour is read from one image, with texture
    /// coordinates or without.
    fn mapped_parts(world: &mut World, count: usize, uvs: bool) {
        let pixels = crate::scene::Pixels {
            width: 2,
            height: 1,
            rgb: vec![[255, 0, 0], [0, 0, 255]],
            repeat: [true, false],
        };
        let mut images = Assets::<Image>::default();
        let image = images.add(maps::image(&pixels, true));
        world.insert_resource(images);
        for index in 0..count {
            let name = add_part(world, "Leaf", index);
            let mut prototypes = world.resource_mut::<Prototypes>();
            let part = prototypes.get_mut(&name).unwrap();
            part.color_map = Some(image.clone());
            let mesh = part.mesh.clone();
            if uvs {
                let mut meshes = world.resource_mut::<Assets<Mesh>>();
                let mut mesh = meshes.get_mut(&mesh).unwrap();
                mesh.insert_attribute(Mesh::ATTRIBUTE_UV_0, vec![[0.0, 0.0]; 3]);
            }
        }
    }

    #[test]
    fn an_image_is_entered_once_and_named_after_the_first_part_that_reads_it() {
        let mut world = world();
        root(&mut world);
        mapped_parts(&mut world, 2, true);

        let doc = scene_doc(&mut world).unwrap();
        let names: Vec<&str> = doc.images.iter().map(|image| image.name.as_str()).collect();
        assert_eq!(names, ["Leaf_0_color"]);
        assert_eq!(doc.images[0].repeat, [true, false]);
        for part in &doc.parts {
            assert_eq!(part.color_map.as_deref(), Some("Leaf_0_color"));
            assert_eq!(part.normal_map, None);
        }
    }

    #[test]
    fn a_part_with_an_image_and_no_texture_coordinates_is_an_error() {
        let mut world = world();
        root(&mut world);
        mapped_parts(&mut world, 1, false);

        let err = scene_doc(&mut world).unwrap_err().to_string();
        assert!(err.contains("no texture coordinates"), "got: {err}");
    }

    /// A label rides on the prim it was put on, an instanceable one included,
    /// and the document says what namespace it is authored in.
    #[test]
    fn attributes_land_on_their_prim_in_the_roots_namespace() {
        let mut world = world();
        let root = root(&mut world);
        let name = add_part(&mut world, "Leaf", 0);
        world.spawn((
            Name::new("Leaf_00"),
            UsdReference(name),
            UsdAttributes::default()
                .with("share", 0.25)
                .with("flag", true),
            ChildOf(root),
        ));

        let doc = scene_doc(&mut world).unwrap();
        assert_eq!(doc.namespace, "boxlab");
        let leaf = &doc.root.children[0];
        assert!(leaf.instanceable);
        assert_eq!(
            leaf.attributes,
            UsdAttributes::default()
                .with("flag", true)
                .with("share", 0.25)
                .0
        );
        assert!(doc.root.attributes.is_empty());
    }

    /// A collision proxy is a prim in its own right — no geometry, no
    /// reference, and nothing to instance. It is the shape a physics engine
    /// reads instead of the mesh beside it.
    #[test]
    fn a_collider_becomes_a_capsule_prim() {
        let mut world = world();
        let root = root(&mut world);
        world.spawn((
            Name::new("Collision"),
            capsule(0.04, 0.0, 1.8),
            ChildOf(root),
        ));
        // Shorter than its own caps: a sphere, rather than a capsule with a
        // negative side, which USD would take without a word.
        world.spawn((Name::new("Stub"), capsule(0.5, 0.0, 0.2), ChildOf(root)));

        let doc = scene_doc(&mut world).unwrap();
        let node = &doc.root.children[0];

        assert_eq!(node.type_name, "Capsule");
        assert_eq!(
            node.collider,
            Some(Capsule {
                radius: 0.04,
                height: 1.8 - 2.0 * 0.04
            })
        );
        assert_eq!(node.xform.unwrap().translate, [0.0, 0.0, 0.9]);
        assert!(node.reference.is_none() && !node.instanceable);

        assert_eq!(doc.root.children[1].collider.unwrap().height, 0.0);
    }

    /// The invariant `instanceable` rests on: USD would keep the prim and
    /// silently drop its descendants, so the export refuses instead.
    #[test]
    fn a_referencing_prim_may_not_have_children() {
        let mut world = world();
        let root = root(&mut world);
        let name = add_part(&mut world, "Stem", 0);
        let tube = world
            .spawn((Name::new("Tube"), UsdReference(name), ChildOf(root)))
            .id();
        world.spawn((Name::new("Leaf_00"), ChildOf(tube)));

        let err = scene_doc(&mut world).unwrap_err().to_string();
        assert!(err.contains("must be leaves"), "got: {err}");
    }

    /// A layer that rebuilds itself respawns its subtree after its siblings;
    /// the document has to read the same whichever layer moved last.
    #[test]
    fn siblings_are_emitted_in_name_order_whatever_order_they_were_spawned_in() {
        let mut world = world();
        let root = root(&mut world);
        world.spawn((Name::new("Planting"), ChildOf(root)));
        world.spawn((Name::new("Cover"), ChildOf(root)));
        world.spawn((Name::new("Terrain"), ChildOf(root)));

        let doc = scene_doc(&mut world).unwrap();
        let names: Vec<&str> = doc.root.children.iter().map(|c| c.name.as_str()).collect();
        assert_eq!(names, ["Cover", "Planting", "Terrain"]);
    }

    /// The viewer's camera, lights and UI are unnamed, and neither they nor
    /// anything under them may reach the document.
    #[test]
    fn unnamed_entities_and_their_subtrees_are_skipped() {
        let mut world = world();
        let root = root(&mut world);
        let anonymous = world.spawn(ChildOf(root)).id();
        world.spawn((Name::new("Hidden"), ChildOf(anonymous)));
        world.spawn((Name::new("Kept"), ChildOf(root)));

        let doc = scene_doc(&mut world).unwrap();
        let names: Vec<&str> = doc.root.children.iter().map(|c| c.name.as_str()).collect();
        assert_eq!(names, ["Kept"]);
    }

    /// The library is the tuning knob's output, so it has to be reproducible:
    /// same world, same bytes.
    #[test]
    fn the_document_is_reproducible() {
        let mut world = world();
        let root = root(&mut world);
        for i in [3, 0, 2, 1] {
            let name = add_part(&mut world, "Leaf", i);
            world.spawn((
                Name::new(format!("Leaf_{i:02}")),
                UsdReference(name),
                ChildOf(root),
            ));
        }

        let once = scene_json(&mut world).unwrap();
        let twice = scene_json(&mut world).unwrap();
        assert_eq!(once, twice);

        let doc = scene_doc(&mut world).unwrap();
        let names: Vec<&str> = doc.parts.iter().map(|p| p.name.as_str()).collect();
        assert_eq!(names, ["Leaf_0", "Leaf_1", "Leaf_2", "Leaf_3"]);
    }

    #[test]
    fn a_world_with_no_root_cannot_be_exported() {
        let err = scene_doc(&mut world()).unwrap_err().to_string();
        assert!(err.contains("no `UsdRoot`"), "got: {err}");
    }

    /// A part whose mesh was dropped from `Assets<Mesh>` would export as a
    /// reference to geometry that never gets written.
    #[test]
    fn a_part_without_its_mesh_is_an_error() {
        let mut world = world();
        root(&mut world);
        world.resource_mut::<Prototypes>().insert(
            "Leaf",
            0,
            Part {
                mesh: Handle::default(),
                color: [0.0; 3],
                roughness: 0.5,
                reflectance: 0.5,
                translucency: 0.0,
                thickness: 0.0,
                double_sided: false,
                collision: None,
                heightfield_resolution: None,
                color_map: None,
                normal_map: None,
            },
        );

        let err = scene_doc(&mut world).unwrap_err().to_string();
        assert!(err.contains("not in `Assets<Mesh>`"), "got: {err}");
    }
}
