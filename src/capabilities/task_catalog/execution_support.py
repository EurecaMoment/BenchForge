"""Static execution coverage; catalog reads never import dataset generators."""

from capabilities.task_catalog.observation_contracts import execution_template_id
from capabilities.task_catalog.catalog_source import WORLD_INPUTS
from capabilities.task_catalog.registry import world_program
from capabilities.task_catalog.interactive_programs import (
    INTERACTIVE_PROGRAM_IDS, NATIVE_EPISODES, SYMBOLIC_EPISODES, LONG_HORIZON_STRUCTURED_SCHEMA,
)

PARAMETER_GENERATORS = {
    f"{task}-T{i:02}" for task in ("C01", "C04", "C44", "P001", "P002") for i in range(1, 4)
} | {"C43-T01", "C43-T03"}


NATIVE_CENTER_COUNT = "native-center-count/v1"
DEPTH_LABELS = ("Smaller", "Larger", "Same")
MOUNT_CONTRACT = 'benchforge.embodied-sensor-mount/v1'
CAMERA_SELECTORS = {
    "id": "/frame_id",
    "convention": "/camera/convention",
    "matrix_layout": "/camera/matrix_layout",
    "depth_kind": "/depth_kind",
    "transform": "/camera/T_world_camera_usd",
}


PUBLIC_PROGRAM_IDS = frozenset({
    'C45-T03',
    'C47-T02', 'C47-T03',
    'C34-T01', 'C34-T03', 'C36-T03', 'C38-T02', 'C38-T03', 'C39-T03', 'C40-T03', 'C42-T02', 'C42-T03',
    'C31-T01', 'C31-T03', 'C50-T01', 'C51-T02', 'C51-T03', 'C54-T03', 'C59-T02', 'C59-T03',
    'C36-T02', 'C37-T02', 'C37-T03', 'C39-T02', 'C40-T02', 'C50-T02',
    'C45-T02', 'C46-T01', 'C46-T03', 'C55-T03',
    'C41-T02', 'C41-T03', 'C52-T02', 'C58-T02', 'C60-T02', 'C61-T03',
    'C26-T02', 'C26-T03',
    'C10-T01', 'C18-T01', 'C26-T01', 'C35-T01', 'C37-T01', 'C38-T01', 'C39-T01',
    'C40-T01', 'C41-T01', 'C45-T01', 'C52-T01', 'C53-T01',
    'C54-T01', 'C58-T01', 'C59-T01', 'C61-T01', 'C64-T01', 'C71-T01', 'C72-T01',
    'C71-T02', 'C71-T03', 'P004-T02', 'P004-T03',
    'C74-T01', 'C74-T03', 'P004-T01', 'C34-T02', 'C36-T01', 'C42-T01', 'C46-T02',
    'C49-T03', 'C50-T03', 'C75-T03', 'C31-T02', 'C51-T01',
    'C08-T02', 'C08-T03', 'C10-T03', 'C18-T02', 'C52-T03', 'C54-T02', 'C55-T02', 'C58-T03',
    'C18-T03', 'C35-T02', 'C35-T03', 'C53-T02', 'C53-T03', 'C61-T02', 'C64-T02', 'C64-T03',
})
PUBLIC_VARIANT_INPUTS = {
    'C54-T01': 'bearing and target are numerical angles in degrees clockwise. Derive the target bearing from accepted cues.',
    'C47-T02': 'Use object=beam and support from scene.supports_x_m. Centered beam size_m=[0.4,0.14,0.12], '
               'mass_kg=0.2, support_height_m=0.36. Specify physics model ovphysx_cpu, version, seed, hz=240, ticks=1440.',
    'C40-T01': ('views is an array of occupied [x,y,z] integer cells. direction is the collapsed '
                'axis x, y or z. options maps each ID to an array of projected [u,v] cells in remaining axis order.'),
    'C71-T02': 'Binary grid, start/goal and ordered waypoints as [row,col]. rules={ordered:true,allow_repeats:true,shortest:bool}. Four-neighbor moves.',
    'C71-T03': 'Binary grid, start/goal as [row,col], nonnegative budget. costs={nodes:matrix,include_start:bool}. Four-neighbor moves.',
    'P004-T02': 'State, goal and forbidden predicate ID lists. Named actions map to require/add/remove lists. Forbidden at every step.',
    'P004-T03': 'State and goal predicate lists, rules mapping action IDs to require/add/remove lists, nonnegative costs by action ID.',
    'C74-T03': ('parameters.object is one of 2-4 public IDs. Each parameters.history row contains numeric time and '
                 'one nonempty location label per ID, e.g. {"time":0,"box":"shelf","ball":"floor"}. '
                 'Use at least three observations; the target visits at least three successive locations '
                 'after collapsing consecutive repeats, and at least one distractor changes location.'),
    'C26-T02': 'views maps view IDs to local [lower,higher] pairs, matches maps local IDs per view to global IDs, transforms maps each view to 1 or -1. query=[first,second].',
    'C26-T03': 'facts lists [lower,higher] pairs on a common axis. query=[first,second]. Use less than, greater than or unknown (Insufficient information).',
    'C08-T02': 'floorplan.rooms_m maps IDs to simple polygon vertices [x,y] in metres; room is one of those IDs.',
    'C08-T03': 'Use the same floorplan with orthogonal polygons; excluded lists rectangles [xmin,ymin,xmax,ymax] in metres.',
    'C10-T03': 'scene.obstacles_m lists closed world AABBs [min,max]; base and target XYZ metres; straight zero-width tool.',
    'C18-T02': 'calibration_view declares centered_undistorted_frontoparallel, height_px, span_px, span_m, depth_m; options maps four IDs to degrees.',
    'C35-T02': 'grid [width,depth,height] up to 4 cells per axis; views maps xy, xz, yz to occupied projected coordinate pairs.',
    'C35-T03': 'grid [width,depth,height] up to 4 cells per axis; views maps xy, xz, yz to occupied projected coordinate pairs.',
    'C52-T03': 'rules declares initial facts, deterministic actions and optional budget; plans maps option IDs to action lists.',
    'C53-T01': ('parameters.map declares nodes and at least one of edges_directed or edges_undirected. '
                 'Each edge field is an array of [from,to] node ID pairs. start and goal are node IDs. '
                 'routes maps option IDs to ordered node IDs. The public graph must show the same allowed edges.'),
    'C53-T02': ('parameters.map declares nodes and at least one of edges_directed or edges_undirected. '
                 'Each edge field is an array of [from,to] node ID pairs. start and goal are node IDs. '
                 'costs is a complete list [from,to,cost]. '
                'Supply at least two traversable start-to-goal routes (IDs to node lists) with a unique cheapest route '
                'and a genuine alternative that could win under changed costs.'),
    'C53-T03': 'position and route use integer [x,y] unit cells, +X east and +Y north; heading is cardinal '
               'or a multiple of 90 degrees counterclockwise from east. actions maps option IDs '
               'to forward, right, turn around or left. Equivalent JSON forms are {"forward":1} and '
               '{"turn":"left"}, {"turn":"right"}, {"turn":"around"}. Numeric turns use '
               'turn_deg in degrees counterclockwise in XY. Show the IDs and the same commands '
               'in the public options; measure only the first unit step.',
    'C54-T02': 'Heading and actions are degrees clockwise; choose all equal minimum exact rotations modulo 360.',
    'C55-T02': 'state.center_m, translation and objects use world XYZ metres; objects maps candidate IDs to center coordinates.',
    'C58-T03': 'goal_predicates.all lists required facts, optional ordered_events needs observation.event_log; observation.facts is the final state.',
}
NATIVE_PROGRAM_INPUTS = {
    'C32-T02': 'scene={views,objects}, at least two calibrated views at distinct positions; descriptions map IDs to kind and signed-axis facts about visible entities.',
    'C32-T03': 'scene={views,objects}, at least two calibrated views at distinct positions; graphs map IDs to complete nodes (kinds) and edges (one signed-axis fact per object pair).',
    'C60-T03': 'views list calibrated cameras of distinct centers; pointA and pointB each bind one stable surface point in multiple depth/instance samples. Unit m or cm.',
    'C66-T02': 'views: calibrated static indices. calibration="world XYZ metres, yaw radians about +Z". Detect all non-square upright cuboids as class cuboid with size along local XYZ, yaw of local X.',
    'C67-T02': 'scene: view indices. frame="world XYZ". Detect visible non-anchor IDs with AABB and description "+X relative to A" using dominant signed world center delta from anchor.',
    'C67-T03': 'scene: view indices. Describe all visible IDs with AABB and "kind=box; +X relative to A". Use up to max_relations (1-3) nearest visible peers by distance then ID.',
    'P003-T02': 'scene: view indices. Three visible object IDs; sentence_limit 3-4. All lexically sorted pairs as "A +X B; A +Y C; B +Y C", signed dominant world center difference.',
    'P003-T03': 'views: public indices. Sorted pairs as "A -X B; A unknown C". +X means first mask centroid lies to the right; unknown iff no shared view.',
    'C63-T01': 'observer={view_index,position,heading,hfov,min_fraction}, XYZ metres, world unit direction and HFOV degrees. target is an axis-aligned box ID. Use in-frame silhouette area.',
    'C63-T02': 'target={id,view_index,min_fraction}; position, heading and hfov in degrees must match the native eye camera. Use visible fraction of in-frame box silhouette.',
    'C65-T01': 'image={object,view_index}; exact visible contour, square vs non-square rectangle or circle. Native instance segmentation required.',
    'C68-T02': 'container: open-top box of five axis-aligned panels. object: axis-aligned box. Include inner boundaries and opening plane within 1e-7m.',
    'C68-T03': 'views: multiple public indices displaying all candidates. Five-panel open-top container; include only boxes fully inside, tolerance 1e-7m.',
    'C65-T02': 'views: 2 or 3 non-collinear public image indices sharing exactly one visible native primitive.',
    'C69-T02': 'A/B: distinct solid box IDs; image: main index with crossing rays; depth_views: supporting side indices showing both.',
    'C69-T03': 'A/B: distinct axis-aligned solid boxes; exact contact, exclude nonzero gaps or overlaps under 1e-6 m.',
    'C62-T02': 'Specify uniform box object, size_m, center_m, mass_kg, friction, normal_force_per_pad_N, torsional_radius_m, pad_size_m, min_jaw_m, max_jaw_m, joint_limits_m, lift_m, axes=world XYZ gantry, jaws +/-X, approach -Z, contact_normals=[[1,0,0],[-1,0,0]]. Each contact maps ID to approach_origin_m and contact_center_m. stability_test model=uniform box, soft-finger friction ellipse, vertical_acceleration_m_s2=[0,1,2].',
    'C62-T03': 'scene.physics and scene.stability_test as C62-T02. poses map IDs to approach_origin_m and contact_center_m. Select all valid IDs. Obstacles use conservative world AABBs.',
    'C62-T01': 'Accepted cuboid and geometric grasp interface with pad size, axis clearances and candidate approach poses.',
    'C19-T02': 'person=static rig ID, two opposite front/back RGB views, markers={id:[[u0,v0],[u1,v1]]} for both hands. Use the same ID per hand across images and accepted per-part instance masks.',
    'C25-T02': 'person=static rig ID, object=distinct visible entity ID. Upright frontal RGB with native part masks. Label left/right relative to chest, opposite camera side with a 1 cm margin.',
    'C19-T03': 'Accepted object ID, visible public view, and a semantic front axis authored in accepted USD.',
    'C23-T01': 'Two public views of the same axis-aligned box building, with native world normals and instance IDs.',
    'C23-T02': 'Two public views of one axis-aligned building; views={building:ID,markers:[[u,v],[u,v]]}. Verify marked facade normals.',
    'C29-T02': 'partial_map={grid_spec,grid} replayed from history. new_view is final public index. Changed cell IDs use zero-based row,column.',
    'C29-T03': 'All calibrated depth indices in views. query={first:ID,second:ID,axis:row/column}. Compare indices with less than, same or greater than.',
    'C29-T01': 'Public depth views and grid_spec with XY origin, cell size, floor height and included object kinds.',
    'C30-T01': 'Public view of the accepted pull handle; USD handle relationship and tool jaw opening.',
    'C30-T02': 'goal={object,control,travel_m,reach_m}, points={id:[u,v]}. Public overhead RGB, aligned depth and instance. Bind benchforge:press:<control> to a world-anchored Z prismatic joint on a dynamic collidable cube at its upper stop. Press downward from camera plane, within one pixel of face center.',
    'C30-T03': 'object, goalA and goalB each {control,travel_m,reach_m}. Two distinct C30-T02 controls on the same accepted asset, public overhead RGB. Return points={A:[u,v],B:[u,v]} within one pixel of each face center.',
    'C67-T01': 'Accepted world AABBs and world coordinates for the declared geometry classes.',
    'P003-T01': 'Two visible accepted entity IDs and the world XYZ frame.',
    'C07-T03': 'First calibrated image; visible solid axis-aligned plate ID, full silhouette, thickness projects to at least two pixels. Unit mm.',
    'C09-T02': 'First calibrated view of three to five complete axis-aligned board silhouettes. objects lists their accepted IDs.',
    'C09-T03': 'First calibrated view, IDs A and B are the answer choices. Require actual and apparent longest spans in opposite orders.',
    'C08-T01': 'Accepted rectangular room bounds; parameters.room is the room ID.',
    'C11-T03': ('Two to five public image indices, condition={category:kind}. Count visible persistent IDs once. '
                'For an explicit public object roster set parameters.candidates to the same persistent IDs.'),
    'C12-T02': 'scene.object selects an upright nonsquare box. Choices by ID: center and size in metres, yaw_deg about +Z.',
    'C12-T03': 'Two to four objects of category. box_sets maps IDs to lists of [min,max] world boxes. One-to-one IoU >= 0.5.',
    'C13-T02': 'Unique category object left of anchor ID, frame=world XYZ, left is -X. Candidate IDs to world boxes.',
    'C13-T03': 'Two or three conditions each {category:kind} or {signed axis:anchor ID}. Candidate IDs to world boxes.',
    'C14-T02': 'Accepted object ID and semantic USD relationship suffix, markers map IDs to [column,row] in first view.',
    'C14-T03': 'Accepted object ID and semantic USD relationship suffix, centroid of visible part pixels [column,row].',
    'C19-T01': 'Semantic asset front, frame=world XY. Use signed dominant horizontal axis.',
    'C23-T03': 'reference={building:ID,index:image index}, candidates map IDs to image indices with world normals.',
    'C27-T02': ('viewA and viewB.index are positions in the ordered public media list, starting at zero. '
                'Use an actual accepted semantic relationship suffix for part.name, with object ID and pixel '
                '[column,row]. viewB.markers maps public choice IDs to [column,row] pixels. '
                'Use C27-T03 for matching whole objects.'),
    'C27-T03': ('Each view has a zero-based media index and markers mapping public IDs to [column,row]. '
                'S4 may supply marker_entities mapping public IDs to accepted visible entity IDs instead of markers '
                'to generate instance pixels. Include every visible source object in viewB. objects lists two to five '
                'public source marker IDs. Supply labeled RGB slots to generate both marker images.'),
    'C12-T01': 'One target of the accepted geometry kind; candidate ID to AABB [min,max], metres; IoU >= 0.5.',
    'C13-T01': 'Exact unique accepted object label and candidate ID to AABB [min,max], metres.',
    'C14-T01': 'First public image; exact unique object label; candidate ID to [column,row].',
    'C22-T01': 'Building entity ID; first image is the north reference, second image is the query. Use north, south, east or west.',
    'C27-T01': 'Two calibrated images with optical depth; first point [column,row], second candidate IDs to pixels.',
    'C10-T02': 'Open-top five-panel box and rigid axis-aligned boxes. scene={start_m,end_m} gives vertical center path. Test full sweep with clearance.',
    'C11-T02': 'Closed region.bounds_px=[left,top,right,bottom], projected center and visible ratio strictly above region.min_visible_fraction. Solid box targets.',
    'C28-T01': 'viewA/viewB are image indices. Compare visible vs unobstructed projected box pixel fractions. Use A, B or same within epsilon.',
    'C28-T02': 'views maps two IDs to image indices. Same 8x8 regular samples per box face, native instance and optical depth within 0.01 m.',
    'C28-T03': ('Two distinct public captures in A/B order and an accepted entity ID. BenchForge binds '
                'viewA and viewB to the first and second capture. Use A, B, both or neither.'),
    'C32-T01': ('Fixed world XYZ dominant signed axis of A relative to B. parameters.descriptions maps distinct option '
                'IDs to distinct values from +X, -X, +Y, -Y, +Z, -Z. The public choices are rendered from those values; '
                'use the stem and context to identify A/B and explain the shared world frame.'),
    'C55-T01': 'First calibrated public view, entity IDs A/B and signed yaw in degrees (positive turns right).',
    'C63-T03': 'Target entity ID and a map from viewpoint ID to public image index.',
    'C65-T03': 'Single accepted primitive and mutually exclusive classes from sphere, cylinder, cone, cube and cuboid.',
    'C66-T03': 'One registered RGB-D sensor_files publication with include_rgb=true and pixel_stride 2/4/8/16. pointcloud specifies pixel_stride, boxes=visible point AABB in camera optical metres, groups=4-connected sampled pixels, dominant channel margin >=64. classes are red, green or blue.',
    'C66-T01': 'Accepted world AABBs and the declared class set of geometry kinds.',
    'C68-T01': 'First calibrated image and polygon vertices [column,row]; boundary counts.',
    'C69-T01': 'Two accepted axis-aligned closed box primitives; only positive volume counts.',
    'C02-T02': 'First public image, zero-based pixel {row,column}, four IDs to {value,unit:m}; one match within 1e-6 m.',
    'C02-T03': 'Off-axis pixel {row,column} of first calibrated view; ray distance in metres.',
    'C03-T02': 'First view, visible solid axis-aligned box ID; nearest surface distance in metres.',
    'C03-T03': 'First view, visible entity ID, options mapping IDs to {value,unit:m}; one center distance within 1e-6 m.',
    'C05-T02': 'A and B must identify visible entities and are the candidate IDs. Compare center ranges.',
    'C05-T03': 'Three to six visible entity IDs in objects. Order by distinct axial center depth.',
    'C06-T02': 'Four to eight {id,row,column} points and a separate reference. Groups: front sorted, same unordered, back sorted. Epsilon in metres.',
    'C06-T03': 'Three to seven {id,row,column} points. Include reference ID in strict axial depth order.',
    'C02-T01': 'First public image; parameters.pixel={row,column}, zero based.',
    'C17-T02': 'First calibrated view, world Z up, zero roll, upward pitch positive.',
    'C17-T03': 'First calibrated view, convention=world Z up, pitch up positive, roll about camera back.',
    'C20-T02': 'A/B are zero-based public view indices. Return A or B for greater world-Z height.',
    'C20-T03': 'A/B/C are zero-based public view indices. Return B or C for smaller camera-center distance to A.',
    'C21-T02': 'Public view indices A/B. calibration=USD camera to world, column vectors, metres. Four ID to 4x4 A-to-B transform options.',
    'C21-T03': 'Public view indices A/B, common center. Candidate IDs to 3x3 A-to-B USD column-vector rotations.',
    'C22-T02': 'Reference and target indices, visible object ID. Front defined by reference, right is clockwise in world XY.',
    'C22-T03': 'Reference index and three to four view IDs mapped to same-height image indices; clockwise around visible object.',
    'C24-T02': 'Three accepted entities. between_rule={strict_axis:X/Y/Z} or {segment_epsilon_m:number} in world XYZ.',
    'C24-T03': ('First frame visible IDs. relation={anchor:ID,signed_axis:+X/-X/+Y/-Y/+Z/-Z,epsilon_m:number}. '
                'For a bounded lookup, list the exact visible entity IDs in question_spec.options, optionally with '
                'descriptions after a colon. parameters.candidates must match if provided. '
                'Without options, declare the same candidate IDs in the question or ask about all visible entities. '
                'For a single RGB-D frame, select a roster whose projected centers sample the same entities '
                'and whose depth supports the same signed-axis comparison.'),
    'C25-T03': 'World XYZ position, heading clockwise from +Y, signed clockwise turn in degrees. Use left, right, behind or in front.',
    'C17-T01': 'First public image at zero pitch; convention=right-hand rule about the camera back axis.',
    'C20-T01': 'parameters.A/B are zero-based public image indices; axes=right, up, back. Use left, right, up, down, in front or behind.',
    'C21-T01': 'parameters.A/B are zero-based public image indices.',
    'C24-T01': 'Accepted entity IDs A/B; frame=world XYZ. Ask A relative to B, the dominant signed axis of A minus B. '
               'Public labels use +X, -X, +Y, -Y, +Z, -Z or their exact positive_x/negative_x style aliases. '
               'Include the vertical alternatives unless the public scene fixes both targets at the same height.',
    'C25-T01': 'Accepted entity IDs A/B/C, world +Z up. Use left, right, in front or behind.',
    'C60-T01': 'Accepted entity IDs A/B, expressed in world XYZ metres.',
}


# Requirements of the registered motion solvers. Other trajectory programs
# (events, physical actions, navigation) need their own acquisition strategies.
BODY_TRACK_MINIMUM = {
    'C16-T01': 1, 'C16-T02': 2, 'C16-T03': 2,
    'C33-T01': 1, 'C33-T02': 1, 'C33-T03': 1, 'C43-T02': 1,
}


TRAJECTORY_PROGRAM_INPUTS = {
    'C48-T02': 'frames maps IDs to all public indices; event={kind:falling_world_z,object:body_prim}; require distinguishable, strictly descending body positions.',
    'C48-T03': 'frames maps IDs to all public indices; motion_rule={start_frame,objects,max_step_m}; use two jointly necessary body track constraints.',
    'C49-T01': 'clip={object,frames}, stages maps candidate IDs to movement directions; measured clip must fit one observed stage.',
    'C49-T02': 'video={object,frames}; event is an unambiguous observed movement phase. Return the immediately preceding phase direction.',
    'C56-T02': 'images list start/end public samples. action_spec names a native end-effector pose, world_yaw signed turns and bounded legal command count.',
    'C56-T03': 'Shared C56-T02 inputs. plans maps IDs to candidate action lists; return all legal lists that achieve the measured final yaw.',
    'C57-T02': 'frames list public indices in observation order. action_spec.world_yaw_deg maps action IDs to signed turns; each consecutive pose is matched.',
    'C57-T03': 'frames list ordered public indices. sequences maps option IDs to world_m and yaw_deg steps; match all observed pose transitions.',
    'C33-T02': 'Target native body and video={sample_ticks,seconds_per_tick,centers_m} with at least 3 observed samples. Report signed axis and speed trend.',
    'C33-T03': 'trajectory_plot={object,track:{sample_ticks,seconds_per_tick,centers_m}}; description options map IDs to {direction,speed}.',
    'C43-T02': 'video={sample_ticks,seconds_per_tick,centers_m} must match registered observations, exact body prim and interval=[first,last] native ticks. Sum consecutive observed center distances and divide by elapsed seconds.',
    'C72-T02': 'Earlier displayed frame_id, object ID and box_spec={width,height,coordinates:pixel_xyxy_half_open}; native instance masks.',
    'C72-T03': 'history lists ordered native steps; use exact target ID and room names. Return last visible tick and zero-based media evidence index.',
    'C74-T02': 'history lists public native ticks. Report confirmed room names, collapsing consecutive repeats, and first media index for each visit.',
    'C73-T03': ('parameters.history contains {time,positions_m} for all the displayed native frames in order. '
                 'time is the registered step, not seconds or a 0-based frame index. positions_m maps '
                 'exactly A and B public body IDs to measured XYZ metres. relation is +X, -X, +Y, -Y, +Z or -Z '
                 'for the dominant signed axis of A minus B. The relation must occur in the displayed sequence.'),
    'C75-T02': 'Complete consecutive native history of {time,inventory} with sorted object IDs. Use distinct ticks for removals and re-additions.',
    'C76-T02': 'frames maps labels to public indices; event.first_observed_in and condition use object, position_world_m and radius_m.',
    'C76-T03': ('parameters.frames maps labels to zero-based indices of displayed native frames. Each of 2-3 goals '
                 'uses object (exact path or a unique persistent public body ID), position_world_m and radius_m. '
                 'Confirm the measured object enters each radius in strictly increasing frame order.'),
    'C15-T02': 'Registered fixed-center camera frames. Use turn left, turn right, tilt up, tilt down, stationary.',
    'C15-T03': 'Four option IDs mapping to {translation, yaw}. Translation in starting camera axes and yaw turn left/right.',
    'C16-T02': 'objects maps public IDs to measured prim paths; camera_motion=fixed or ordered camera_world matrices. Movement above 0.0001 m.',
    'C16-T03': 'objects maps public IDs to measured prim paths. Use signed dominant world axes or stationary within 0.0001 m.',
    'C15-T01': 'Registered native public frames with fixed camera orientation. Use left, right, up, down, forward or backward.',
    'C16-T01': 'Registered native fixed-camera frames; exact native object prim path; world XYZ. Use stationary or a signed world axis.',
    'C33-T01': 'Registered native body motion and candidate descriptions under world XYZ.',
    'C48-T01': 'Public labels to displayed frame indices and a declared monotonic world-axis cue.',
    'C56-T01': 'Registered robot end-effector samples and a frozen world-axis step/action interface.',
    'C57-T01': 'Registered fixed-orientation samples and a frozen world-axis step/action interface.',
    'C73-T02': 'Native tick time, anchor body ID and relation={frame:world XYZ,dominant_direction:signed axis,positions_m:public ID to XYZ}.',
    'C75-T01': 'Adjacent public native steps t1/t2; region={scope:full_scene,inventories:[sorted initial IDs,sorted final IDs]}. Require native object_presence receipts for changes.',
    'C73-T01': 'Registered public samples; exact native physics tick and native object prim paths.',
    'C76-T01': 'Registered public frame candidates; target native prim, world position and radius.',
}


PHYSX_ENVIRONMENT = 'BenchForge isolated CPU PhysX manipulation scene v1'
GRIPPER_ACTIONS = {
    'close': {'action': 'close'},
    'open': {'action': 'open'},
    'move': {'action': 'move', 'offset_m': 'world XYZ metres; length at most 0.24'},
    'wait': {'action': 'wait'},
}
JOINT_ACTION = {'joint': {'action': 'joint', 'position_m': 'target travel in 0–0.32 metres'}}


def native_interaction_parameters(template_id):
    """Public inputs for the scene actually instantiated by this program."""
    common = {'environment': PHYSX_ENVIRONMENT}
    if template_id == 'C82-T02':
        return {**common, 'door': 'blue hinged door, top view, closed when horizontal, threshold in radians',
                'action_spec': {'joint': {'action': 'joint', 'angle_rad': 'target angle in 0–1.2 radians'},
                                'wait': GRIPPER_ACTIONS['wait']}}
    if template_id == 'C83-T02':
        return {**common, 'object': 'orange rigid cube', 'container': 'closed enclosure at XY (0.45, 0) metres',
                'destination': 'green ground region centred at XY (0, 0) metres',
                'action_spec': GRIPPER_ACTIONS | JOINT_ACTION}
    if template_id == 'C81-T02':
        return {**common, 'object': 'orange rigid cube', 'anchor': 'blue post at XY (0.62, 0) m',
                'relation': 'within 0.055 m of the point 0.17 m left (-X)',
                'action_spec': GRIPPER_ACTIONS}
    if template_id == 'C81-T03':
        return {**common, 'goal': 'Lift, release and settle the cube within 0.055 m of the green target.',
                'perturbation_rule': 'After action two the target shifts from X=0.45 to X=0.35 m, Y=0.',
                'action_spec': GRIPPER_ACTIONS}
    if template_id == 'C82-T03':
        return {**common, 'goal': 'Open the drawer at least 0.18 m and hold for 0.5 s.',
                'constraints': 'Drawer position must stay below 0.27 m throughout execution.',
                'action_spec': {**JOINT_ACTION, 'wait': GRIPPER_ACTIONS['wait']}}
    if template_id == 'C83-T03':
        return {**common, 'workflow_goal': 'Open the closed lid, lift and place the cube inside, retract and close.',
                'constraints': 'Open beyond 0.25 m before insertion. Retract above 0.21 m before closing.',
                'action_spec': GRIPPER_ACTIONS | JOINT_ACTION}
    if template_id == 'C81-T01':
        return {**common, 'object': 'orange rigid cube',
                'destination': 'green ground region centred at world XY (0.45, 0) metres',
                'action_spec': GRIPPER_ACTIONS}
    if template_id == 'C82-T01':
        return {**common, 'drawer': 'blue single-axis drawer',
                'action_spec': {**JOINT_ACTION, 'wait': GRIPPER_ACTIONS['wait']}}
    if template_id == 'C83-T01':
        return {**common, 'object': 'orange rigid cube',
                'appliance': 'enclosure centred at world XY (0.45, 0) metres with a blue sliding lid',
                'action_spec': GRIPPER_ACTIONS | JOINT_ACTION}
    raise ValueError('Unknown native manipulation template')


def fixed_program(template_id):
    """Return the immutable executable binding of this template revision."""
    entry = supports(template_id).get('native_derivation')
    return entry['oracle'] if entry else None


def template_program_binding(template):
    """Resolve the answer program from a compiled V3 contract or the registered catalog."""
    if 'composition_anchor' in template and 'operator_program' in template:
        from capabilities.task_catalog.composed_templates import program_binding

        return program_binding(template['id'])
    return fixed_program(template['id'])


def camera_inputs(view_path):
    return {name: {"path": str(view_path), "selector": pointer}
            for name, pointer in CAMERA_SELECTORS.items()}


def center_inputs(evidence_path, entity_ids):
    def field(entity, name):
        escaped = entity.replace("~", "~0").replace("/", "~1")
        return {"path": str(evidence_path), "selector": f"/entities/{escaped}/{name}"}
    return [{"id": field(entity, "id"), "center": field(entity, "current_center")}
            for entity in entity_ids]


def _retained_support(adapter, requirements=None):
    from capabilities.task_catalog.observation_contracts import MULTI_ROOM_CONTROLLER_VERSION

    required = requirements or {}
    live = required.get('retained_sensor_channels', [])
    horizon = required.get('long_horizon_controller')
    if adapter == 'C82-T01':
        return {
            'schema': 'benchforge.retained-interaction/v1', 'controller_version': 'ovphysx-single-dof/v1',
            'required_scene': ['fixed_base_articulation', 'one_driven_prismatic_or_revolute_joint',
                               'enabled_link_colliders', 'perspective_camera'],
            'required_controls': ['success', 'budget_failure'],
        }
    versions = {
        'C81-T01': ['ovphysx-contact-gripper/v1', MULTI_ROOM_CONTROLLER_VERSION],
        'C83-T01': ['ovphysx-contact-gripper-joint/v1'],
    }.get(adapter)
    if not versions:
        return None
    selected = horizon or (MULTI_ROOM_CONTROLLER_VERSION if live else None)
    return {
        'schema': 'benchforge.retained-interaction/v2',
        'controller_versions': [selected] if selected else versions,
        'long_horizon_controller_versions': [selected] if selected else versions,
        'required_controls': ['success', 'budget_failure'],
        'answer_step': 'Use the executed action index from the successful control.',
        **({'required': True} if selected else {}),
        **({'sensor_channels': live} if live else {}),
        **({'long_horizon_required': True} if horizon else {}),
    }


# Report whether templates include built-in procedural generators and evidence binding capabilities, clarifying verification scope.
# A single accepted static RGB observation can seed these acquisition contracts.
# These adapters construct a witness from the same inputs used by the oracle.
STATIC_INSTANCE_FAMILIES = {
    'C05-T01': 'axial_comparison', 'C05-T02': 'range_comparison',
    'C05-T03': 'axial_order', 'C13-T02': 'relative_box',
}

# Multiview, trajectory and interactive sources require an explicit selection.
STATIC_RGB_SOURCES = frozenset(STATIC_INSTANCE_FAMILIES) | frozenset({
    'C01-T01', 'C12-T01', 'C12-T02', 'C12-T03', 'C13-T01', 'C13-T03',
    'C14-T01', 'C24-T03', 'P002-T01',
})

NATIVE_QUESTION_TEMPLATES = frozenset(STATIC_INSTANCE_FAMILIES) | frozenset({
    'C01-T01', 'C14-T01', 'C15-T01', 'C15-T03', 'C21-T01', 'C21-T03', 'C24-T03', 'C27-T03',
})


def _native_question_hint(template_id):
    if template_id not in NATIVE_QUESTION_TEMPLATES:
        return {}
    guidance = {}
    if STATIC_INSTANCE_FAMILIES.get(template_id) == 'relative_box':
        guidance['solver_fields'] = {
            'parameters.anchor': 'accepted entity ID',
            'parameters.category': 'exact geometric kind',
            'parameters.frame': 'world XYZ, left is -X',
            'parameters.boxes': 'candidate IDs to world AABBs [[xmin,ymin,zmin],[xmax,ymax,zmax]] in metres',
        }
    return {'native_question': {
        **guidance,
        'stage': 'S4',
        'request': {'evidence_row_id': '<accepted S3 row ID>', 'native_question': True},
        'instructions': 'Use this minimal row for a new native draft. Preserve allocated seed and slot in '
                        'question_spec.difficulty when assigned. Use one accepted RGB frame for center distance, '
                        'depth, range, box, point localization or world-axis selection, '
                        'or two ordered RGB frames for camera or matching tasks. All S4 checks still apply.',
    }}


def supports(template_id, *, observation_requirements=None):
    from capabilities.task_catalog.template_admission import registered_revision

    row = registered_revision(template_id)
    if row is not None:
        from capabilities.task_catalog.composed_templates import program_binding

        if 'operator_program' not in row:
            return supports(execution_template_id(row), observation_requirements=observation_requirements)
        adapter = row.get('controller_id')
        requirements = row.get('observation_requirements') if observation_requirements is None else observation_requirements
        retained = _retained_support(adapter, requirements)
        if retained and retained.get('long_horizon_controller_versions'):
            retained['long_horizon_schema'] = LONG_HORIZON_STRUCTURED_SCHEMA
        shortcuts = {}
        if row['protocol']['interaction_required'] and row.get('reasoning_contract'):
            if not (retained or {}).get('required'):
                shortcuts['shortcut_actions'] = (
                    'Map each omission control ID to a completed base-task action sequence satisfying only the reduced goal.'
                )
            if retained:
                shortcuts['shortcut_executions'] = (
                    'Map each omission control ID to an item-bound retained execution receipt satisfying only the reduced goal.'
                )
        return {
            'program_generator': False, 'evidence_binding': True,
            'native_derivation': {
                    'schema': 'benchforge.native-derivation/v1', 'oracle': program_binding(template_id),
                    'program': row['operator_program'],
                    'inputs': row['candidate_design']['evidence_requirements'],
                    **({'evidence_roles': row['evidence_roles']} if 'evidence_roles' in row else {}),
                    **shortcuts,
            },
            **({'controller_id': adapter} if adapter else {}),
            **({'retained_interaction': retained} if retained else {}),
        }
    if program := world_program(template_id):
        return {
            'program_generator': True, 'evidence_binding': True, 'world_program': program,
            'scope': 'Program-generated world with a frozen profile, seed and difficulty',
            'collection': (
                'Enable allow_new_scenes and declare assessment.scenes.program_worlds as a list of '
                '{template_id, profile_id, seed, difficulty, count}. S2 generates worlds and S3 binds evidence. '
                'S4 can use the generated prompt or author a revision. Physical evidence requires native capture.'
            ),
            'native_derivation': {
                'schema': 'benchforge.native-derivation/v1', 'oracle': 'world.v1',
                'inputs': dict(WORLD_INPUTS),
            },
        }
    if template_id in NATIVE_EPISODES or template_id == 'C47-T01':
        retained = _retained_support(template_id, observation_requirements)
        return {
            'program_generator': False, 'evidence_binding': True, 'scope': 'native CPU PhysX execution',
            'native_derivation': {
                'schema': 'benchforge.native-derivation/v1', 'oracle': template_id.lower() + '/v1',
                'inputs': NATIVE_EPISODES.get(template_id, 'Rigid-body release, horizon and candidate outcomes.'),
            },
            **({'fixed_parameters': native_interaction_parameters(template_id)}
               if template_id in NATIVE_EPISODES else {}),
            **({'retained_interaction': retained} if retained else {}),
        }
    if template_id in SYMBOLIC_EPISODES:
        return {
            'program_generator': False, 'evidence_binding': True, 'scope': 'executed symbolic episode',
            'native_derivation': {
                'schema': 'benchforge.native-derivation/v1', 'oracle': template_id.lower() + '/v1',
                'inputs': SYMBOLIC_EPISODES[template_id],
            },
        }
    if template_id in TRAJECTORY_PROGRAM_INPUTS:
        return {
            'program_generator': False, 'evidence_binding': True, 'scope': 'registered native trajectory replay',
            'native_derivation': {'schema': 'benchforge.native-derivation/v1', 'oracle': template_id.lower() + '/v1',
                                  'inputs': TRAJECTORY_PROGRAM_INPUTS[template_id]},
        }
    if template_id in PUBLIC_PROGRAM_IDS | NATIVE_PROGRAM_INPUTS.keys():
        public = template_id in PUBLIC_PROGRAM_IDS
        return {
            **_native_question_hint(template_id),
            "program_generator": template_id in PARAMETER_GENERATORS,
            "evidence_binding": True,
            "scope": "fixed replay from public parameters" if public else "fixed replay from accepted capture",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": template_id.lower() + "/v1",
                "inputs": (NATIVE_PROGRAM_INPUTS.get(template_id) or PUBLIC_VARIANT_INPUTS.get(template_id)
                           or "Exact question parameter bindings"),
            },
        }
    view_and_extent = {
        "C03-T01": ("native-camera-distance/v1", {"frame_id": "first public native view",
                    "entity_id": "accepted entity matching parameters.object"}, "3D camera-center distance in metres"),
        "C06-T01": ("native-pixel-depth-groups/v1", {"frame_id": "first public native view"},
                    "supply parameters.points and reference as public {id,row,column}; split by reference depth and sort each group"),
        "C07-T02": ("native-longest-span/v1", {"entity_id": "accepted entity matching parameters.object"},
                    "longest local geometric span in centimetres"),
    }
    if template_id in view_and_extent:
        oracle, fields, scope = view_and_extent[template_id]
        return {"program_generator": False, "evidence_binding": True, "scope": scope,
                "validation": "replay from accepted native capture evidence",
                "native_derivation": {"schema": "benchforge.native-derivation/v1", "oracle": oracle, "inputs": fields, **fields}}
    if template_id == "C05-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            **_native_question_hint(template_id),
            "scope": "optical-axis depth ordering for two objects in an accepted camera frame",
            "validation": "replay using the certified camera transform and accepted object centers",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": "native-camera-depth-order/v1",
                "inputs": {"camera": camera_inputs("<accepted capture/<camera>.json>"),
                           "objects": center_inputs("<accepted capture/evidence.json>", ["<A>", "<B>"])},
                "answer_labels": list(DEPTH_LABELS),
                "record.parameters": {"camera": "public frame ID", "A": "accepted entity ID",
                               "B": "distinct accepted entity ID", "epsilon": "depth tolerance in metres"},
            },
        }
    if template_id == "C07-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "dominant axis of an accepted mesh",
            "validation": "replay from the accepted flattened USD and entity evidence",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": "native-mesh-axis/v1",
                "inputs": {"entity_id": "accepted entity matching the public object"},
                "entity_id": "accepted entity matching the public object",
            },
        }
    if template_id == "C09-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "compare the longest local geometric extent of two accepted meshes",
            "validation": "replay from accepted flattened geometry or axis-aligned inspected bounds",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": "native-mesh-size-order/v1",
                "inputs": "Use accepted geometry for record.parameters.A and B; no separate selectors are required.",
                "record.parameters": {"A": "accepted entity ID", "B": "distinct accepted entity ID",
                               "dimension": "longest_local_span", "epsilon": "size tolerance in metres"},
            },
        }
    if template_id == "C11-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "count distinct accepted 3D centers within the stated radius, excluding the anchor",
            "question_spec": "Use {radius} in the stem or conditions to render the same numeric radius as "
                             "the oracle. When including the placeholder, write the unit as metres or m.",
            "validation": "service replay from accepted native JSON selectors",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": NATIVE_CENTER_COUNT,
                "inputs": {"objects": center_inputs("<accepted capture/evidence.json>", ["<anchor>", "<candidate>"])},
                "object_scope": "Include the anchor exactly once and every candidate in the publicly declared counting set. Replay excludes the anchor from the count.",
                "record.parameters": {"anchor": "matching native entity ID", "radius": "positive radius in metres",
                                  "counting_set": "distinct accepted candidate IDs with visible public markers; "
                                                  "may be bound by question_spec.marker_labels instead"},
            },
        }
    result = {
        **_native_question_hint(template_id),
        "program_generator": template_id in PARAMETER_GENERATORS,
        "evidence_binding": True,
        "scope": "calibrated synthetic geometry / explicit rules"
        if template_id in PARAMETER_GENERATORS
        else "requires task-specific source evidence and oracle; no generic substitute",
        "validation": "adapter tests and generated artifacts; not real-world validity or training transfer",
    }
    if template_id in PARAMETER_GENERATORS:
        result["native_derivation"] = {
            "schema": "benchforge.native-derivation/v1",
            "oracle": "parameter-oracle/v1",
            "inputs": "Bind each oracle input to an accepted JSON field or certified retained-frame selector.",
        }
        if template_id == "C01-T02":
            result["scope"] = ("accepted static views of two certified world-axis-aligned solid boxes, or "
                               "synthetic sphere records with certified radii; mesh-only scenes need another "
                               "distance template or an authorized compatible scene")
            result["native_derivation"].update(
                inputs="For an accepted static capture, set parameters.A and B to two distinct certified "
                       "world-axis-aligned solid box IDs. BenchForge binds their exact geometry. "
                       "The synthetic sphere generator uses its own certified centers and radii.",
                calculation="Return exact non-negative surface separation in metres; exclude penetration. "
                            "Mesh bounding boxes cannot serve as surface truth.")
        if template_id in {"C01-T01", "C01-T03", "C04-T01", "C04-T02"}:
            leaf = {"path": "<accepted capture/evidence.json>", "selector": "/entities/<entity_id>/current_center"}
            obj = {"center": leaf}
            if template_id.startswith("C04"):
                obj = {**obj, "id": {**leaf, "selector": "/entities/<entity_id>/id"}}
            recipe = {"objects": [obj, obj]}
            if template_id == "C01-T03":
                recipe["requested_unit"] = {"path": "<accepted JSON>", "selector": "<unit field>"}
            result["native_derivation"]["inputs"] = recipe
            result["native_derivation"]["calculation"] = (
                "math.dist(objects[0]['center'], objects[1]['center']); preserve the full float. "
                "Return {'value': distance, 'unit': 'm'} for C01-T01. C01-T03 returns the exact native requested_unit; multiply by 100 only for cm."
                if template_id.startswith("C01") else
                "Sort candidates by (math.dist(anchor.center, candidate.center), candidate.id). "
                "C04-T01 returns {'choice_id': first_id}; C04-T02 returns {'sequence': ordered_ids}.")
            result["native_derivation"]["object_order"] = (
                "Use parameters.objects as the distinct candidate IDs only. Bind parameters.anchor to a "
                "separate entity ID or {camera_view: 0} using a calibrated public media index. "
                "BenchForge resolves centers and scores candidate marker_labels when declared." if template_id.startswith("C04")
                else "Two measured points in order. Replace each placeholder with the corresponding certified field.")
    return result


def event_requirement(template, requirements=None):
    from capabilities.scene_library.trajectory_events import validate_event

    requirements = template.get('observation_requirements') if requirements is None else requirements
    if requirements is None:
        return None
    if not isinstance(requirements, dict):
        raise ValueError('Template observation requirements must be an object')
    if 'event' not in requirements:
        return None
    event = validate_event(requirements['event'], subject_key='subject_role')
    parameters = {parameter['name'] for parameter in template['parameters']}
    for key in ('subject_role', 'other_role'):
        if key not in event:
            continue
        role = event[key]
        if role.split('.', 1)[0] not in parameters or any(not part for part in role.split('.')):
            raise ValueError(f'Native event {key} must name a declared template parameter or its object field')
    return event


def episode_requirements(template, annotations):
    """Keep capture requirements per template, with a separate batch policy."""
    base = (template.get('controller_id') if 'composition_anchor' in template
            else template.get('base_template_id', template['id']))
    robot = bool(annotations.get('require_robot_locomotion'))
    event = event_requirement(template)
    requirements = template.get('observation_requirements') or {}
    physical_interaction = requirements.get('require_physical_interaction', False)
    embodied_sensor = requirements.get('sensor_mount_contract') == MOUNT_CONTRACT
    if type(physical_interaction) is not bool:
        raise ValueError('require_physical_interaction must be a boolean')
    channels = requirements.get('channels', ())
    from capabilities.task_catalog.observation_contracts import sensor_channels

    sensors = sensor_channels(channels)
    tracks = BODY_TRACK_MINIMUM.get(base) if 'operator_program' not in template else None
    kinds = {role['kind'] for role in template.get('evidence_roles', {}).values()}
    return {
        **({'minimum_body_tracks': tracks} if tracks else {}),
        **({'sensor_channels': sorted(sensors)} if sensors else {}),
        'motion_source': ('body' if base in {'C48-T02', 'C48-T03', 'C49-T01', 'C49-T02', 'C56-T02', 'C56-T03', 'C16-T01', 'C16-T02', 'C16-T03', 'C33-T01', 'C33-T02', 'C33-T03', 'C43-T02', 'C47-T01', 'C73-T01', 'C73-T02', 'C73-T03'}
                          or robot or event or physical_interaction else 'camera'),
        **({'event': event} if event else {}),
        **({'require_physical_interaction': True} if physical_interaction else {}),
        'registered_trajectory': bool(robot or event or physical_interaction or embodied_sensor
                                      or annotations.get('require_native_episode')
                                      or sensors or 'trajectory' in kinds or base in TRAJECTORY_PROGRAM_INPUTS
                                      or (base == 'C75-T03' and requirements.get('native_object_lifecycle') is True)),
        'interactive_episode': template['protocol']['interaction_required'],
        'history_access': template['protocol'].get('history_access_required', False),
        **({'public_sensor_request': {'rgbd_point_cloud': {
            'depth_kind': 'axial_depth', 'include_rgb': True, 'pixel_stride': 2}}}
           if base == 'C66-T03' else {}),
        'robot_locomotion': robot,
    }
