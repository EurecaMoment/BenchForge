"""Serializable scene schemas, fields and authoring description."""

from capabilities.scene_authoring.validation.asset_policy import GUIDANCE as SCENE_ASSET_POLICY_GUIDANCE
from capabilities.scene_authoring.contracts.mounting import SCHEMA as MOUNTING_SCHEMA

SCENE_V1_MAX_OBJECTS = SCENE_V2_MAX_OBJECTS = 512

SCENE_SCHEMAS = ('benchforge.scene/v1', 'benchforge.scene/v2')

SCENE_MAX_ROOMS = 64

SCENE_MAX_ZONES = 256

SCENE_MAX_PORTALS = 256

SCENE_MAX_ASSETS = 1024

LIGHT_KINDS = {'point', 'spot', 'area', 'directional', 'sun', 'environment'}

LIGHT_FIELDS = {'id', 'kind', 'position', 'direction', 'color', 'intensity', 'temperature', 'size', 'angle', 'inner_cone_deg', 'outer_cone_deg', 'cast_shadows', 'enabled', 'environment_id'}

RENDER_ENVIRONMENT_FIELDS = {'renderer', 'samples_per_pixel', 'exposure'}

RENDERERS = {'RaytracedLighting', 'PathTracing', 'CorexDirectLighting'}

SPATIALTREE_RECORDING_FIELDS = {'scenario_id', 'split'}

SCENE_OBJECT_ID = r'[A-Za-z_][A-Za-z0-9_]{0,63}'

APPEARANCE_FIELDS={'roughness','metallic','specular','ior','texture_id','texture_tint','uv_scale_m','native_opacity_multiplier'}

SCENE_SCHEMA_DESCRIPTION = '''Return only a complete JSON SceneProgram with schema="benchforge.scene/v1" or "benchforge.scene/v2", scene_id (USD identifier), title, objects, cameras and assumptions (strings).
Both versions use the configured Isaac Sim isaacsim_rpc.v1.SimulationService endpoint. The source schema accepts 512 objects and 64 cameras. Use the live endpoint capabilities to determine supported capture sizes and camera batches. No local desktop simulator is required.
Keep scene metadata concise and preserve user requirements. Requested question counts belong to downstream question generation; semantic_layers do not substitute questions, collection or evidence.
Each object requires id,label,kind,size:[x,y,z] meters,xy:[x,y] WORLD position,support:"ground"|another_object_id,base_z:height offset above support,dynamic:boolean,mass_kg:number. For a dynamic body supply mass_kg of at least .001, or zero with a positive physics.density_kg_m3 to derive mass from collision geometry. Static mass may be zero. Optional yaw_deg defaults to zero. IDs use ASCII letters,digits,underscores and start with a letter or underscore; references preserve case.
support="ground" refers to world Z=0 and does not create a collider. Author floors and walls explicitly. Resolve support chains before positioning children; list order is irrelevant. IDs must exist and chains cannot be cyclic. Child bottom = support top + base_z. Negative floor heights and distant cameras are allowed without changing schema.
Portable capture kinds are box,sphere,cylinder (axis Z),container (five separate walls, open top),composite and registered mesh. Native catalog kinds need an explicit providers.IsaacSim4A100.asset_sources binding to an uploaded real asset. Do not substitute a proxy robot or box for a requested native model. TRELLIS meshes can act as physical rigid bodies, including props to push or grasp. A pose-baked robot cannot perform joint actuation, active grasping or locomotion; use a supported Isaac Sim articulated asset whose joints and drives are verified from live catalog and simulation evidence. Imported asset bounds may require additional native evidence.
For a real asset uploaded in this conversation, use kind="native" and native_asset:{asset_id,relative_path,size:[source_x,source_y,source_z],source_up_axis:"Y"|"Z",fix_base?:boolean,preserve_articulation?:boolean}. Copy the asset_id and relative_path returned by benchforge_isaac_sim upload; never supply a host source path or change deployment configuration. native_asset.size is the source extent in meters before up-axis conversion; object size is the requested Z-up scene extent. Y-up source dimensions become [x,z,y] before scaling. This handle is checked against the conversation at admission and queued execution. Use preserve_articulation:true with metre-scale Z-up USD and omit fix_base to retain authored joints, drives, colliders and rigid bodies. Keep the object at its authored size for retained joint control. Author actual USD joints with UsdPhysics.PrismaticJoint, RevoluteJoint or FixedJoint and bind their body relationships. Metadata joint labels and body relationships on an untyped prim do not create a simulator joint. Static validation does not certify articulation, locomotion, flight, contact or visual acceptance; inspect native capture and control receipts.
For generated assets supply generation with a detailed prompt and the existing asset-tool parameters. After asset generation, use the registered asset_id on a mesh object. Capture sends its source UVs, opaque base color and metallic-roughness textures to Isaac Sim over gRPC. Keep the registered mesh and textures together. For a paired Gaussian asset select render_representation="mesh" when requesting mesh capture. Gaussian primary-surface annotations require a separate supported route.
Meshes preserve source proportions through uniform_fit. size is a bounding limit, not independent axis stretching. Optional mesh_transform:{orientation_deg_xyz:[x,y,z],scale_mode:"uniform_fit"} applies documented source-coordinate conversion, then X/Y/Z rotation, then uniform scaling; yaw_deg places it in the scene. Do not infer semantic pose by PCA. Actual oriented mesh bounds determine placement.
Object color:[r,g,b] in 0..1 is optional; named material base_color takes precedence. Portable appearance supports roughness and metallic constants. materials:[{id,name,base_color,roughness,metallic}] bind through material_id; object appearance overrides constants. Source mesh vertex colors remain available. Texture networks, texture_id, texture_tint, uv_scale_m, ior, specular and native_opacity_multiplier cannot be implicitly flattened into this renderer.
Composite parts require shape (box,sphere,cylinder),size,offset,color; optional rotation_deg_xyz,material_id,appearance. Parts inherit parent material constants unless a named part material or appearance overrides them. Rotate each part about its center in X/Y/Z order, then offset; object yaw is last. Dimensions are finite positive meters up to 1000 with no automatic minimum thickness. Declared composite size is the placement envelope; preview reports actual part bounds and support faces without clipping or resizing.
Optional physics:{static_friction,dynamic_friction,restitution,collider:"convexDecomposition",mass_source:"synthetic_prior"}. These are uncalibrated priors. Static geometry still requires collision and native bounds evidence. The native physics rollout and final transforms are separate from visual acceptance.
Cameras require position and target, differing by more than .0001m. Optional id, label for display, up, focal_length_mm, horizontal_aperture_mm, exposure and required_object_ids; defaults are 24mm and 36mm. up must be nonzero and nonparallel to the view direction. Close-up and vertical views are allowed. Aim using world-space geometry after resolving support heights. Set required_object_ids to the distinct SceneProgram IDs that must appear in a specific view. A required static object wholly outside the frustum fails preflight. Check occlusion, image clipping and recognizable detail in the capture. Native matrices, rendered field of view and readout supply calibration. camera.exposure.compensation_ev alone adjusts the active scene exposure in stops (+1 doubles exposure). Explicit photographic controls f_stop,time_seconds,iso,responsivity select an absolute camera setup with USD defaults for omitted controls. The controls use USD photographic exposure semantics. Cameras targeting a room are checked against its floor and ceiling; role:"external" or allow_external:true denotes an intentional exterior view.
Optional top-level fields are rooms,zones,portals,assets,materials,lights,navigation,affordances,interactions,semantic_layers,scene_graph,provenance,render_environment.
Room:{id,name,bounds:{center:[x,y,z],size:[x,y,z]},floor_z?,representation:"bounds_only"|"explicit_objects"|"imported_geometry",geometry?:{object_ids:[IDs],notes?},semantic_role?}. Zone:{id,name,bounds,room_id?,purpose?}. Bounds are semantic regions and create no geometry. Objects may reference room_id,zone_id,material_id and add semantic_labels,affordances,tags,metadata,source_ref; object affordances are string lists.
Portal:{id,kind,position,size,from_room?,to_room?,passable?}. Navigation fields: agents,waypoints,edges,clearance_m,source. They declare intent, not proven traversability.
Assets metadata:{id,kind,uri?,size?,provenance?:{source?,generator?,prompt_id?,license?,measured?}} does not import arbitrary paths. Scene graph:{nodes:[],edges:[{source,target,relation?}]}. Semantic layers:[{id,name,labels?,authority:"simulator"|"official"|"imported"|"generated"|"unknown"}]. Provenance fields:sources,generator,created_by,revision,notes. Keep the saved S1 reference unchanged. For existing plans with different object names, add a separate sources entry {kind:"scene_brief_object_bindings",scene_design_id,bindings:{planned_object_name:authored_object_id}}. Bind each planned object to a distinct existing object, with its original role and relations. Generated labels are not official or measured.
The scene adapter does not execute legacy apply_force,robot_push,record_trajectory declarations. For synchronized camera and body observations, consult benchforge_isaac_sim action=guide and use the supported open-session sequence: camera edit if needed, physics.step, world.observe and scene.capture with an authored Camera prim. For robot control or applied forces, verify the required action and session family in the live catalog. Preserve and report any unmet requirement.
Portable render_environment accepts renderer:"PathTracing", "RaytracedLighting", or "CorexDirectLighting", samples_per_pixel of at least 16, and exposure:0. Omit renderer for new production ScenePrograms. TianShu production selects hybrid by default, including for older programs carrying PathTracing. For views requiring indirect illumination or an exact path-traced baseline, explicitly select path_trace by zero-based camera index in capture_options.view_render_modes. The selected SimulationService determines the available renderer and sampling ceiling. For new path-traced views, compare 32/64/128 samples with CPU denoising and select the lowest tier passing the frozen quality checks; retain 1024 for an explicitly required full baseline. Repair exposure, materials and camera coverage before changing integrators.
Portable lights use id,kind:"environment"|"area",color,intensity,enabled. Area requires position and supports direction and size:[width,height] in meters. Environment lights may set environment_id to a registered HDR map from benchforge_scene_catalog; the map supplies directional illumination and reflections, while area lights add local sources. Intensity is linear radiance, so balance the HDR environment and area lights together. Point/spot/directional/sun, temperature and individual shadow overrides remain unsupported by this capture adapter.
Read benchforge_scene_catalog for adapter limits and benchforge_isaac_sim action="catalog" for current server-native capability and availability. Parameters are synthetic priors. Native job acceptance is not completion, and actual captures do not by themselves certify realism or benchmark acceptance.'''

SCENE_SCHEMA_DESCRIPTION += '\n' + MOUNTING_SCHEMA + '\n' + SCENE_ASSET_POLICY_GUIDANCE
SCENE_SCHEMA_DESCRIPTION += ('\nDynamic bodies also support physics.gravity_enabled, linear_damping, angular_damping, '
    'center_of_mass (local meters) and diagonal_inertia (principal moments in kg m²). Convex hull and convex '
    'decomposition colliders are supported on meshes. Contact material and mass are estimates unless measured. '
    'Let PhysX derive the center of mass and inertia from geometry where measurements are unavailable. '
    'Optional USD rigid-body settings are principal_axes (unit quaternion [w,x,y,z]), density_kg_m3, '
    'kinematic_enabled, starts_asleep, linear_velocity_m_s and angular_velocity_deg_s. Use kinematic mode '
    'for a body driven by authored motion. Collision geometry is enabled by default. Formal production '
    'requires collider evidence for every declared object. Keep collisions enabled in production scenes.')
