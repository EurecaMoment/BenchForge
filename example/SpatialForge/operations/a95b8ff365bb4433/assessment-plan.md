# Indoor Scene Spatial Understanding Evaluation Set (Office, Living, Reading Roles, 100 Questions) Production Plan

This round's partitioning rules: 40 training questions for the office, 30 validation questions for the meeting room, and 30 test questions for the reading area; 4/3/3 questions per template respectively. The evaluation package retains all partitions, SFT includes only training questions, and mixed data does not generate a training archive.


This plan targets three newly constructed indoor simulation scenes (office workspace, living reception corner, reading tea corner), producing 10 questions for each of the 10 precise measurement templates from the 89-task/267-template catalog, totaling 100 questions. These cover four indoor spatial capabilities: distance perception, size perception, camera-reference depth comparison, and conditional counting. All ground truths derive exclusively from official asset measurements, SceneProgram authored geometry, and Isaac collection receipts (post-settling entity centers/poses). Public media consists of annotated versions of real captured images, with questions designed not to leak answers. Scene selection constraints: `selected_scenes` is empty and `allow_new_scenes=true`, so this plan references no historical scenes or their derivatives. Reuse of deleted cube/geometric box replacement scenes and their derivatives from the scene library `policy.json` is strictly prohibited. Execution is divided into five stages: S1 Planning, S2 Scene Collection and Acceptance, S3 Annotation and Ground Truth, S4 Template-based Question Generation, and S5 Quality Inspection and Packaging. Each stage produces verifiable artifacts on disk and awaits user review.

## Evaluation Goals and Boundaries

-
  Measurement capability: N01 distance perception (between entities and camera reference frame)
  Specific evaluation question: When the model under test sees only multi-view real captures with scale cues, can it correctly estimate the geometric center distance between objects, the shortest surface distance, the distance from objects to marker points, and correctly compare optical axis depth in the camera coordinate system?
  Success criteria: Design goal: All 60 questions across 6 templates in C01/C03/C04/C05 satisfy information firewall and protocol binding; numerical questions report accuracy within tolerance and MAE using tau=max(0.02m, 0.05*|gt|); comparison/ranking questions report accuracy and Kendall tau.
  Scope boundary: Does not test real robot operation success rate, does not test dynamic kinematics (no C43/C44 type temporal questions), does not issue absolute distance questions from single scale-less RGB images (prohibited by protocol).
-
  Measurement capability: N02 Size Awareness
  Specific evaluation question: Given calibrated multi-views and object ID markers, can the model under test correctly estimate the longest edge of an object's local bounding box (in cm) and correctly compare the true lengths of two objects under perspective differences?
  Success criteria: Design goal: 20 questions total for C07-T02 and C09-T01; length questions scored using tau=max(0.005m, 0.05*|gt|); comparison questions ensure both objects have same-dimension definitions and are not equal length, including near-far pairing distractors where pixel size contradicts real length.
  Scope Boundaries: Do not measure world-axis AABB dimensions (listed separately from local axes); do not measure sub-millimeter thin-slice thickness.
-
  Measurement capability: Conditional object counting (C11, associated with N10/N11)
  Specific evaluation question: Can the model under test correctly deduplicate and count in a calibrated indoor scene using the predicate 'distance to anchor center not exceeding given radius'?
  Success condition: Design goal: C11-T01 total 10 items; integer precision and absolute count error; boundary includes ≤, anchor itself is not counted; radius takes tiers far from actual distance values to eliminate boundary ambiguity.
  Scope Boundaries: Do not test cross-view identity correspondence inference (C11-T03 not selected); do not test occlusion ratio threshold-based counting.

## Capabilities, templates, and question volume allocation

-
  Template: C01-T01
  Number of questions: 10
  Difficulty: Medium: Mixed center distances 0.4–3.5 m, including occluded and off-axis samples
  Measurement conditions: Calibrated multi-view real captures (two different camera positions from the same camera or a single image containing ground scale and known furniture scale cues), objects marked with green boxes + IDs, declaring metric units and center distance definitions
  Selection reason: 3D center distance is the primary test variant for N01, with a template generator; rich indoor furniture pairs, baseline average of 10 questions.
-
  Template: C01-T02
  Number of questions: 10
  Difficulty: Medium-High: Surface spacing 0.03–1.2 m, excluding penetrations and non-horizontal pairs
  Measurement conditions: Same as above; nearest surface points are solved programmatically from authored meshes/analytical AABB nearest points, cases with zero contact are excluded from questions
  Selection rationale: Reporting surface distance and center distance separately is a core confusion item for distance perception; includes a procedural generator
-
  Template: C01-T03
  Number of questions: 10
  Difficulty: Medium: Mark points at floor crosshairs or table corners; draw P markers on public media.
  Measurement conditions: Points must be 3D-locatable and marked in public images; units in meters; do not treat path length as the answer
  Selection reason: Tests generalization of viewpoint-object distance; template includes a procedural generator, with GT provided directly from authored coordinates
-
  Template: C03-T01
  Number of questions: 10
  Difficulty: Medium: Camera optical center to object center 1.0–4.5 m, covering various off-axis angles.
  Measurement conditions: Collection receipts provide calibrated camera matrices per station (externally declare only 'calibrated camera', do not leak numerical poses), inputs have scale; unique object IDs
  Selection reason: Camera reference frame ranging is a basic operation for indoor spatial understanding; no program generator, program oracle binds evidence via simulation camera and entity centers
-
  Template: C04-T01
  Number of questions: 10
  Difficulty: Easy-Medium: 4–6 candidate objects, difference between nearest and second nearest >0.15 m
  Measurement conditions: Unified center distance definition; anchors marked by numbers; all candidates visible in the same media
  Selection rationale: The nearest anchor object is the primary test variant for N01/N11 relationship discrimination; includes a procedural generator
-
  Template: C04-T02
  Number of questions: 10
  Difficulty: Medium: Full ranking of 4–5 objects, adjacent rank difference > 0.12 m, excluding equidistant cases
  Measurement condition: Strict ranking, output ID sequence; evaluate only the full order and Kendall tau, not just the top rank
  Selection rationale: Full ranking better distinguishes ranking shortcuts than binary choice; includes a procedural generator.
-
  Template: C05-T01
  Number of questions: 10
  Difficulty: Easy-Medium: Optical axis depth difference ≥0.25 m yields 'smaller/larger', |Δz|≤0.1 m yields 'same' (this tolerance is written into the question conditions)
  Measurement Conditions: Both targets are in front of the camera with centers within the frame; coordinate system is camera optical axis z (meters), declared in the question conditions.
  Selection rationale: The separation of optical axis depth and Euclidean distance metrics is a primary test slice required by the protocol.
-
  Template: C07-T02
  Number of questions: 10
  Difficulty: Medium: Longest edge 20–222 cm, includes rotated objects (yaw declared)
  Measurement condition: Longest edge of the local bounding box; unit: centimeters; object local axis definitions are provided with axial diagrams in the public calibration card along with authored metadata
  Selection rationale: Dimension-aware primary test variant, directly bound to real asset measurements; avoids world-axis AABB shortcuts
-
  Template: C09-T01
  Number of questions: 10
  Difficulty: Medium-Hard: At least 4 questions involve near-far pairs where pixel size and real length sorting are reversed
  Measurement conditions: Compare along the same dimension (longest edge); two objects are non-equal length (difference ≥ 8%); multi-view provides scale cues
  Selection Rationale: Perspective interference is a key difficulty axis for the N02 protocol, easily constructed in indoor scenes
-
  Template: C11-T01
  Number of questions: 10
  Difficulty: Medium: Radius tiers of 0.8/1.2/1.8/2.4 m, with boundary distance and radius difference >0.15 m
  Measurement conditions: Center distance predicate, anchors excluded, full set comprises all static entities in the scene (public images include panoramic views for verification)
  Selection rationale: Conditional counting directly tests scene-level spatial integration; integer answers have the clearest dependency on GT

## Scenario and collection design

Source strategy: selected_scenes is empty and allow_new_scenes=true for this session: no historical scenes/task_id/revision are referenced; all three scenes are newly created in this session and registered in scene-library/catalog.json after passing collection acceptance. The scene library policy.json deletion list (cube and geometric box replacement scenes and their derived artifacts) is not reusable. Default Isaac official recognizable furniture assets are used, with no simplified geometry exceptions enabled (empty geometry_exceptions declares: this plan contains no simplified geometry experiments).
Selected Scene:

Allow new scenes: True
Target scene count: 3
Scene design:
  -
    Scene Name: Office Workspace
    Measurement Purpose: Handles distance, dimension, camera reference frame, and counting measurements in office scenarios; one project per scene, providing train partition questions for C01/C03/C04/C05/C07/C09/C11.
    Layout: 6.0×5.0×2.8 m rectangular room with four solid walls, floor, and ceiling; a 3 m modular window embedded in the south wall provides directional daylight; the office desk is centered against the north wall, with the office chair facing the desk and leaving legroom; the bookshelf is against the west wall, the filing cabinet against the east wall, the water dispenser in the southeast corner, the potted plant in the corner near the window, and the trash bin within reach beside the desk. Circulation: The pathway from the east circulation band to the desk area is ≥0.9 m.
    Object configuration: office desk, office swivel chair, monitor, bookcase, file storage cabinet, desk lamp, potted plant, water dispenser, single books ×3, mugs ×2, storage boxes, plus authored wall/floor/ceiling composite and window; small items (mugs, books, pen holders/storage boxes) placed on desk/cabinet top support surfaces, dynamic mass and friction declared per synthetic priors.
    View and Capture: view_0 panoramic diagonal camera (covering ≥12 objects), view_1 lateral camera (forming a baseline with view_0 for multi-view scale recovery), view_2 desktop close-up (monitor/mug/books), view_3 bookshelf-file cabinet side close-up; all are calibrated cameras, with horizontal field of view recorded in the capture receipt via focal/aperture.
    Variation Dimensions: Variation dimensions compared to the other two scenes: furniture category combination (office type), object count 16, anchor candidates (desk, cabinet, camera position); object spacing and angles scattered with yaw >15 degrees to avoid axial shortcuts.
    Scene Summary: This is a simulated room for single-person daily office work, designed to measure model capabilities in distance, size, and counting within an office environment. The room measures 6.0×5.0 meters with a height of 2.8 meters, featuring wood_laminate flooring, four solid walls, and a ceiling enclosing the space. A 3-meter modular window embedded in the south wall provides directional daylight, complemented by top area lighting to ensure all furniture is identifiable in real captures. The office desk is centered against the north wall, with a monitor (centered, facing the chair) and two mugs (left side, front edge) placed on the surface; the monitor is physically supported by the desk. The official laptop asset, appearing as an unidentifiable 1.9cm thin plate in captures, has been removed from the soft design (not a hard user requirement). The office chair is positioned in the seating area in front of the desk, facing the monitor screen with legroom preserved; screen orientation corresponds to the office chair, with functional orientation calculated based on calibrated native asset fronts and target positions. A bookshelf stands against the west wall (shelves left empty to accurately reflect verifiable support surfaces), with three books placed vertically on the desk's left corner, the desk's front edge, and the filing cabinet top. A filing cabinet is placed against the east wall, with a group of books centered vertically on its top. The desk lamp is moved to the right end of the desk surface for reading/writing illumination. The water dispenser is placed against the wall in the southeast corner, ensuring it does not block the window. A potted plant is placed in the corner by the window, and a storage box is placed on the floor beside the desk. A continuous pathway is formed from the east-side circulation zone to the front of the desk, with a clear width of at least 0.9 meters, ensuring cabinet door opening directions do not conflict with the chair position. All large items are static, while small items have mass and friction priors; post-settlement centers are provided by simulation receipts, serving as the dual source for public media markers and ground truth.
    Requirements to be met:
      - Indoor scenes with realistic, identifiable assets. Cubes/geometric boxes as furniture substitutes are prohibited (see deletion list in scene-library policy.json).
      - Target volume: 100 items; this scenario accounts for approximately 34 questions in the train split.
      - GT is derived solely from official asset measurements, SceneProgram authored geometry, and Isaac simulation capture receipts; model predictions must not serve as GT
      - Public questions do not leak answers; no absolute distance questions from single-scale RGB images.
    Object purpose:
      -
        Usage and location: room floor, supports all furniture, reference plane starting at world Z=0
      -
        Purpose and Location: North wall, boundary adjacent to the desk
      -
        Purpose and location: South wall, embedded module window, defining the direction of skylight
      -
        Purpose and location: West wall, bookcase attached
      -
        Purpose and location: East wall, file cabinet against the wall, leaving an entry passage.
      -
        Purpose and location: Ceiling, enclosing indoor volume
      -
        Usage and position: South window, real window asset, provides scale and direction cues
      -
        Purpose and location: Main office desk body, centered on the north wall, desktop height approx. 0.76 m, supporting monitor/book group/two mugs
      -
        Purpose and location: Office chair in the seating area in front of the desk, facing the monitor with legroom; functional orientation verified by new captures.
      -
        Usage and location: Monitor, centered on desk facing the chair
      -
        Purpose and Location: Mug, accessible on the left side of the desk
      -
        Usage & Location: Mug, front edge of desk near aisle
      -
        Purpose and Location: Bookcase, against the west wall, books placed in compartments
      -
        Usage and location: Book group, placed vertically at the left corner of the desk
      -
        Purpose and location: Book group, placed vertically centered on top of file cabinet
      -
        Purpose and location: Single book, standing upright on the front edge of the desk, verifying thickness direction
      -
        Usage and position: File cabinet, against the east wall, with a book group on top
      -
        Purpose and location: Desk lamp, right end of the office desk surface, for reading/writing illumination
      -
        Usage and location: Water dispenser, southeast corner, not blocking the window
      -
        Usage and position: Potted plant, corner by the window, defining soft zoning
      -
        Purpose and location: Storage storage box, floor beside desk, accessible position
    Spatial and usage relationships:
      -
        Relation: supported_by
        Specific Description: Four legs on the ground against the north wall, main working surface
      -
        Relation: facing
        Specific Description: Sit at the corresponding desk, face the monitor directly, and maintain leg clearance; verified as usable via new capture.
      -
        Relation: supported_by
        Specifics: Base rests on desk surface, oriented towards chair
      -
        Relation: supported_by
        Specifics: Dynamic small object; settling contact confirmed by simulation receipt
      -
        Relation: supported_by
        Specific description: Same as above, positioned away from Mug 1 to facilitate counting and sorting
      -
        Relation: supported_by
        Specific description: Flat stacked, verify thickness direction
      -
        Relation: supported_by
        Details: Against the west wall, floor-standing; real cabinet shelves
      -
        Relation: supported_by
        Specific description: Book group placed vertically at the left corner of the desk, realistically supported by the desktop
      -
        Relation: supported_by
        Specific Description: Book group placed vertically on center of filing cabinet top, proportionate to cabinet
      -
        Relation: supported_by
        Specific Description: The lamp base rests on the right end of the office desk surface, with height aligned with the monitor.
      -
        Relation: near
        Details: Against the east wall; door swing avoids chair position
      -
        Relation: near
        Specifics: Southeast corner access point, does not obstruct window
      -
        Relation: supported_by
        Specific Description: Corner near window, defines traffic flow
      -
        Relation: near
        Specific description: Floor 0.5 m beside the desk, convenient for access
      -
        Relation: mounted_to
        Specific description: Embedded in the south wall opening plane
    Physical assumptions and verification scope:
      - Static furniture parts mass_kg=0 (static), their position is the authored pose, collision bodies are provided by native USD geometry
      - Mug 0.35 kg, single book 0.4 kg, book group 2.0 kg, storage box 0.5 kg, static friction 0.45, dynamic friction 0.38 are all synthetic priors; contact and settling are based on this native collection receipt, not declared as real measurements.
      - The desk lamp is a static object on the right end of the desk surface, supported by the desk; tipping dynamics are not tested.
      - Walls/floors/ceilings are explicit authored geometry; support=ground positions only relative to Z=0; ground is provided by the floor_a entity.
  -
    Scene name: Living room reception corner
    Measurement Purpose: Reception/rest indoor layouts, testing same template batch performance in spaces dominated by soft furniture; covers ~33 items in dev partition.
    Layout: 5.6×4.8×2.8 m room; sofa against the north wall, two armchairs on the east and west sides facing the coffee table to form a conversational cluster; central rug defines the activity zone; coffee table holds two mugs and a closed book; bookshelf on the west wall, side cabinet on the east wall (reusing file_cabinet), table lamp on the side cabinet, potted plant in the south window corner, storage box beside the sofa. Circulation: ≥1.0 m from the south entrance to the cluster edge, ≥0.45 m legroom in front of chairs.
    Object configuration: two-seater sofa, 2 armchairs, coffee table, bookshelf, file storage cabinet, desk lamp, potted plant, window, 2 mugs, 2 single books, storage box, rug (fabric texture composite, 1.5 cm thick) + walls/floor/ceiling.
    Viewpoints and collection: view_0 panorama (south to north including enclosed area), view_1 low-angle oblique (enhancing perspective difference between near and far objects for C09 reversal pairing), view_2 coffee table close-up, view_3 sofa-bookshelf lateral close-up.
    Variation dimensions: 15 objects; similar soft furniture volumes, harder size comparisons; anchor candidates are the coffee table center and the sofa.
    Scene Summary: This is a simulated living and reception space for three to four people to converse, drink tea, and browse books, designed to measure model spatial judgment in soft-furniture environments. The room is 5.6×4.8 meters with a height of 2.8 meters, enclosed by wood flooring and light-colored walls. A full-width 3-meter modular window on the south wall introduces daylight, working with top area lighting to illuminate the entire space. A two-seater fabric sofa is placed against the north wall, with all four legs on the floor and a 5 cm installation clearance from the wall. One single-seater armchair is placed on each of the east and west sides, both facing the rectangular coffee table in the center of the room. A leg clearance of approximately 0.45 meters is maintained between the chairs and the coffee table, forming a circulation path for seated conversation. A wool-textured carpet is laid flat in the center, with the coffee table resting on it. Two mugs and one upright book are placed on the table surface, supported by the table and awaiting settling verification. A bookshelf stands against the west wall (with empty shelves to ensure verifiable support); a desk lamp is placed on the sideboard against the east wall, with a height of approximately 1.85 meters within reach. A potted plant is placed in the southeast corner near the south window to soften the boundary; a storage box is placed on the floor beside the sofa. Reception seats face the coffee table; the sofa faces south with its back against the north wall. A circulation path is retained outside the seating area, with clearance verified by new captures and floor plan layouts; the installation clearance behind the sofa is not treated as a passage. Large items are static, while cups and books are dynamic; mass and friction are synthetic priors, with final contact and position determined by simulation capture receipts.
    Requirements to be met:
      - Indoor scene, realistic identifiable assets, geometric box substitutes for furniture are prohibited
      - Accounts for approximately 33 questions in the dev partition; GT comes only from official/programmatic/simulation sources
      - Enclosure orientation and aisle clearance are verifiable in real captures; armchairs must be upright and facing the coffee table
      - Public questions do not leak answers
    Object purpose:
      -
        Purpose and Location: Floor, supports all furniture
      -
        Purpose and location: North wall, sofa against it
      -
        Purpose and location: South wall, full-width window
      -
        Purpose and location: West wall, bookcase attached
      -
        Purpose and location: East wall, sideboard attached
      -
        Purpose and location: Ceiling, enclosing indoor volume
      -
        Purpose and location: South window, primary lighting and scale cue
      -
        Purpose and location: Two-seater sofa, centered on the north wall, primary seating
      -
        Usage and location: Armchair, west side facing the coffee table
      -
        Usage and Position: Armchair, east side facing the coffee table, forming a mirrored enclosure with b1.
      -
        Purpose and location: Coffee table, center of the arrangement, surface holds cups and books
      -
        Purpose and location: Carpet, defining the conversation area, with a real thickness of 1.5 cm
      -
        Purpose and Location: Mug, coffee table surface
      -
        Purpose and location: Mug, other side of coffee table surface
      -
        Purpose and Location: Book, placed vertically on coffee table surface
      -
        Purpose and location: Bookshelf, against the west wall
      -
        Usage and position: Book group, placed vertically on the side table next to the lamp
      -
        Purpose and Location: Sideboard (file cabinet asset), east wall, lamp on top
      -
        Purpose and location: Table lamp, top of side cabinet, guest lighting
      -
        Purpose and location: Potted plant, south window corner
      -
        Purpose and Location: Storage box, on the floor beside the sofa
    Spatial and usage relationships:
      -
        Relation: near
        Specific instruction: 5 cm clearance from north wall, front facing south
      -
        Relation: facing
        Specific description: Facing coffee table from west, 0.45 m legroom left in front of chair
      -
        Relation: facing
        Specific description: Facing the coffee table from the east, enclosing with b1
      -
        Relation: supported_by
        Specifics: Four corners rest on the carpet plane; the 1.5 cm carpet lift is confirmed by the settlement receipt.
      -
        Relation: supported_by
        Specifics: Dynamic item on countertop, contact after settling
      -
        Relation: supported_by
        Specifics: Other side of countertop, clear spacing
      -
        Relation: supported_by
        Specific description: Single book standing vertically on the coffee table surface, supported by the table
      -
        Relation: supported_by
        Specific description: Book group vertically placed on sideboard top, adjacent to desk lamp, supported by cabinet top
      -
        Relation: supported_by
        Specific Description: Placed on cabinet top, position and orientation consistent with declared usage function
      -
        Relation: near
        Specific description: Placed against the east wall; drawer opening direction avoids the aisle
      -
        Relation: near
        Specific Description: Against west wall on floor, position and orientation match declared usage function
      -
        Relation: supported_by
        Specific description: Tiled floor, position and orientation consistent with declared usage function
      -
        Relation: near
        Specific description: Corner greenery, does not obstruct circulation
      -
        Relation: near
        Specific description: Side of sofa armrest, easy access
      -
        Relation: mounted_to
        Specific Description: Embedded in south wall, position and orientation consistent with declared usage function
    Physical assumptions and verification scope:
      Sofas/armchairs/coffee tables/cabinets are static (native USD collision bodies, mass_kg=0).
      - Mug 0.35 kg, single book 0.4 kg, book group 2.0 kg, storage box 0.5 kg, static friction 0.45, dynamic friction 0.38 are all synthetic priors; contact and settling are based on this native collection receipt, not declared as real measurements.
      - The carpet is a static thin plate, declared with a real thickness of 1.5 cm; no claim of fabric deformation
      - Lighting is a rendering prior, adjusted based on the identifiability of newly captured objects; no measured illuminance or optical calibration is claimed.
  -
    Scene name: Reading tea corner
    Measurement purpose: Mixed study/tea function zone, providing third group of object spacing distributions; covers ~33 questions in test partition (sealed items reserved for future freezing).
    Layout: 5.4×4.6×2.8m room; two office desks placed side-by-side along the north wall with a 30cm gap, each equipped with a swivel chair facing its respective work target. Two bookcase groups on the east wall open towards the interior; the file cabinet on the west wall serves as storage, with only one storage box on top. The water cooler is located approximately 0.9m north of the cabinet. Two mugs and two sets of books are placed on the desks, with the desk lamp in the front-right area of the left desk. The reading chair under the south window faces the room interior, with a potted plant 1.2m (center-to-center) to its east. Circulation is arranged on the sides and center, ensuring a continuous clear width of at least 0.75m on the east side; do not treat the installation gap behind the reading chair as a passage.
    Object configuration: 2 Office Desks, 2 Office Swivel Chairs, 2 Bookshelves, 1 Monitor, 1 File Storage Cabinet, 1 Water Dispenser, 1 Desk Lamp, 1 Potted Plant, 1 Window, 1 Armchair (window-side reading chair), 2 Mugs, 1 Storage Box, 2 Book Sets.
    Viewpoints and Capture: view_0 panorama, view_1 diagonal high-angle, view_2 tea corner close-up, view_3 bookshelf wall close-up.
    Variation dimensions: Object count 18 (maximum), testing identity deduplication and counting for same-model objects in dual-desk dual-chair setups; mixed placement of flat and vertical books on cabinet tops tests thickness/length dimension confusion.
    Scene Summary: This is a small simulation room combining office, reading, and drinking functions, serving two to three people and providing conditions for counting and identity deduplication of multiple instances of the same model for evaluation. The room is 5.4×4.6 meters with a height of 2.8 meters, featuring light-colored walls and wooden flooring, with a 3-meter modular window embedded in the south wall. Two office desks are placed side-by-side on the north wall with a 30 cm gap between them; each desk is equipped with a swivel chair leaving legroom. The left desk's swivel chair faces its corresponding monitor, with the monitor screen facing the left desk's swivel chair; the right desk's swivel chair faces the right desk's work area, with orientations calculated based on the calibrated native asset front. There are only two mugs in total, each placed within reach on a desk surface. Two sets of books are also placed on the left side of each desk; the right desk already has books and a mug, so occlusion from a single viewpoint does not imply emptiness. The desk lamp is placed in the front-right area of the left desk, supported by the desk surface, staggered from the monitor and book set. Two bookcases are adjacent on the east wall, with openings facing the interior and shelves left empty to ensure support verifiability. A filing cabinet on the west wall is used for daily storage, with only one storage box on top; the cabinet top serves as a storage surface, not a food preparation surface. The water dispenser is against the wall approximately 0.9 m north of the cabinet. A reading armchair is placed under the window, slightly to the west, with its back facing the south window and front facing into the room, leaving approximately 0.3 m installation clearance behind it, with circulation arranged to the side and center of the room. The potted plant is moved to the east of the reading chair, with a center-to-center distance of 1.2 m between them; the continuous east-side passage has a net width of at least 0.75 m, verified by final collection checks. Large items are static; cups, books, and storage boxes have synthetic mass and friction. Final contact, pose, and center are subject to new simulation settling receipts. Public media markers and ground truth are from the same source.
    Requirements to be met:
      - Indoor scene, realistic identifiable assets, geometric box substitutes for furniture are prohibited
      - Handles ~33 questions in the test partition; questions from the same scene are in the same partition, cross-partition leakage is prohibited
      - GT comes only from official/procedural/simulation; identical models of two desks and two chairs must be distinguishable by persistent ID
      - Public questions do not leak answers
    Object purpose:
      -
        Purpose and Location: Floor, supports all furniture and serves as the height reference plane
      -
        Purpose and location: North wall, double desks attached
      -
        Purpose and Location: South wall, window and reading chair
      -
        Purpose and location: West wall, tea corner
      -
        Purpose and location: East wall, double bookcase
      -
        Purpose and location: Ceiling, enclosing indoor volume
      -
        Usage & Location: South window, provides lighting and scale cues
      -
        Purpose and location: Desk 1, west side of the north wall, equipped with a monitor
      -
        Purpose and location: Desk 2, east side of north wall, equipped with mug and book set, spaced 30 cm from c1.
      -
        Purpose and location: Swivel chair 1, facing Desk 1
      -
        Purpose and location: Swivel chair 2, facing Desk 2
      -
        Purpose and location: Monitor, top of Desk 1
      -
        Purpose and location: Mug, top of Desk 1
      -
        Usage and Location: Mug, Desk 2 surface
      -
        Purpose and Location: Bookshelf 1, south side of east wall
      -
        Usage and location: Bookcase 2, north side of east wall, adjacent to c1
      -
        Purpose and location: Book group, standing vertically on the left corner of Desk 1's surface
      -
        Usage and position: Book group, placed vertically at the left corner of Desk 2's surface
      -
        Usage and Location: File storage cabinet on the west wall, with only one storage box on top, used for daily storage purposes.
      -
        Purpose and location: Storage box, sideboard surface
      -
        Purpose and location: water dispenser, 0.8 m north of the side cabinet on the west wall
      -
        Purpose and location: Desk lamp, right-front corner of Desk 1 desktop, reading illumination
      -
        Purpose and Location: Window-side potted plant, located east of the reading chair, centers 1.2 meters apart, preserving continuous east-side passage.
      -
        Purpose and Location: Single reading chair, under the window facing into the room
    Spatial and usage relationships:
      -
        Relation: near
        Specific Description: Against north wall, desktop workspace
      -
        Relation: near
        Specific description: Placed against the north wall, 30 cm from c1
      -
        Relation: facing
        Specific description: Facing the desk, leaving legroom
      -
        Relation: facing
        Specific description: Facing desk surface, position and orientation consistent with declared usage function
      -
        Relation: supported_by
        Specific Description: The base is supported by the left desk; the screen faces the swivel chair at the left desk; orientation is calculated using calibrated native asset front faces.
      -
        Relation: supported_by
        Specific details: Dynamic part, surface settling
      -
        Relation: supported_by
        Specific details: Dynamic part, surface settling
      -
        Relation: supported_by
        Specific description: Book group placed vertically at the left corner of Desk 1, realistically supported by the desktop
      -
        Relation: supported_by
        Specific description: Book group placed vertically on the left corner of Desk 2's surface, supported by the desk, forming a same-model dual-desk distinction with the book group on Desk 1's surface
      -
        Relation: near
        Specific Description: The filing cabinet serves as a daily storage cabinet on the west wall, with storage boxes on top, not used as a food preparation counter.
      -
        Relation: supported_by
        Specific description: Placed on countertop, position and orientation consistent with declared usage function
      -
        Relation: near
        Specific description: Water access point against wall approx. 0.9m north of file cabinet.
      -
        Relation: near
        Specific description: Reading position under the window, back facing the south window, front facing into the room, leaving ~0.3m installation clearance behind, with passage on the side.
      -
        Relation: supported_by
        Specific Description: The desk lamp base is placed at the front-right corner of Desk 1's surface, offset from the monitor and book group at the left corner, providing effective desk lighting.
      -
        Relation: supported_by
        Specific Description: Floor near the window, defining the soft zone
      -
        Relation: mounted_to
        Specific Description: Embedded in south wall, position and orientation consistent with declared usage function
    Physical assumptions and verification scope:
      - Desk/chair/cabinet/window static (native USD collision bodies); dual desks and chairs are same model but distinguishable by world coordinates and persistent IDs
      - Mug 0.35 kg, single book 0.4 kg, book group 2.0 kg, storage box 0.5 kg, static friction 0.45, dynamic friction 0.38 are all synthetic priors; contact and settling are based on this native collection receipt, not declared as real measurements.
      - The desk lamp is a static ornament in the front-right area of the left desk, with its base supported by the surface of Desk 1; tipping is not tested.
      - Window asset transparency is adjusted via the native_opacity_multiplier prior, without claiming optically measured transmittance.
Reuse constraints: Reuse of any historical scenes outside selected_scenes, their capture directories, and derived datasets (including policy.json deletion lists and old artifacts such as operations/fr-eval100) is prohibited. Historical artifacts may only serve as interface format references and must not enter the current GT, media, or statistics. After new scene acceptance, register in scene-library/catalog.json (recording task_id, revision, program path, and acceptance receipt).
Video or panoramic display: Each SceneProgram is first checked via spatialforge_preview for support chains and bounding box conflicts. After fixes, proceed to spatialforge_capture. Post-capture, inspect real images and native receipts per image. Both scene_admission.json and scene_acceptance.json must pass to enter S3. Allow up to two automatic fixes; if still failing, halt at this stage and report gaps honestly.

## Annotation and ground truth sources

Ground truth sources: Three-tier authority: (1) Official asset measurements—Isaac asset library USD geometric bounds (metric bounding boxes registered in native_assets); (2) SceneProgram authored parameters—precise dimensions and poses for walls/floors/point markers and custom composites; (3) Isaac simulation capture receipts—settled_center, world_transform, and camera calibration matrices for each entity in capture/evidence.json. Model predictions (SAM3/DA3/FLUX, etc.) are excluded from the annotation pipeline; this dataset does not use any model output as GT.
Fields and units: One annotation record per entity: scene_id, object_id, label (public name), kind, dynamic, size_xyz_m (official/authored dimensions), authored_center_m and settled_center_m (world coordinate system, Z-up, meters), yaw_deg, longest_local_extent_cm, world_aabb, top_z_m, support_chain, collision receipt summary; one record per camera position: camera_id, image path, resolution, focal_length_mm, aperture_mm, view matrix (raw value from collection receipt), projection intrinsic matrix K; one item per question: item_id, template_id, task_id, protocol_id, parameters, media hash, answer, tolerance_config, seed, split, scene_group_id, provenance (program and receipt paths), question_spec.
Derivation method: Center distance = L2(settled_center_A, settled_center_B); minimum surface gap = 3D gap of authored AABBs max(0, combined per-axis gap) (horizontal gap for lateral pairs on the same support surface); contact and penetration pairs are excluded; camera distance = norm of settled_center in camera space derived from K⁻¹ back-projection and camera-world transform | Euclidean distance to center | and z-component (corresponding to C03/C05 respectively); longest edge = official max(size_xyz) converted to centimeters (authored local bounding box for composite parts); count = cardinality of the full entity ID set based on predicates. All values are derived by the generation script using frozen formulas and cross-checked against evidence.json; objects with deviations >2cm use the receipt's settled_center as authoritative, with discrepancies recorded.
Media and annotation alignment: Public media = real captured PNGs with programmatic projection annotations overlaid: green object boxes are convex hulls of projected AABB octants from evidence collision bodies, with ID text labels above the boxes; marker point P for C01-T03 is drawn as a cross + label via programmatic projection; coordinate origin/pixel system shares the same frame as the view matrix. Verify per-question consistency between 'question object name - media annotation - parameters binding'; use only registered asset labels for object names (e.g., 'office desk', 'bookcase'), no ad-hoc naming.
Validation rules: Automated validation: GT recalculation consistency (comparison of two independent implementations), media files exist and are PNG, answer for each question does not appear in stem/context/options text, C04 adjacent rank difference >0.12m, C05 |Δz| falls within labeled tags, C11 boundary distance and radius difference >0.15m; Manual spot check: At least 1 question per template is verified by humans against real photos to confirm answerability, results recorded in qc/spot_check.md.

## Questioning Rules and Public Samples

Public observations: Public materials = 2–4 real captured views of the same scene (including panoramas and relevant close-ups), objects marked with color boxes + persistent IDs; question conditions declare: metric units, coordinate system definition for distance/depth, marked points in C01-T03 given in images, counting predicates and boundary rules for C11, same judgment tolerance for C05. Absolute distance questions require at least two different baseline views or one view with known-size furniture and ground calibration (satisfying 'calibrated multi-view/recoverable scale' admission). Do not publish camera pose values or any coordinate tables.
Answerability: The answerability of each question stems from a closed loop of three elements: (1) The target object has a clear bounding box and ID in public media; (2) Scale is recovered via multi-parallax or known furniture dimension cues (the protocol-permitted computational version records camera calibration as provided_information); (3) Judgment rules are fully written into the question conditions. During generation, verify that the target's projection in two views is not completely occluded for each question.
Output format: numeric questions: {"value": number, "unit": "m|cm"}; Multiple-choice/label questions: candidate ID or label string; sorting questions: ID array; grouping questions not applicable (C04-T03 not selected); integer questions: non-negative integers. Missing answers/format errors retain the original answer, score 0, and are listed separately.
Difficulty design: distance range 0.3–4.5 m, size range 18–222 cm; C09 intentionally includes 'near-small vs far-large' reversal pairs; C04 ranking includes rank intervals of 0.12–0.35 m; C11 radius tiers include both dense and sparse distributions around anchors. The 10 questions per template are distributed across 4 (train) / 3 (dev) / 3 (test) scenarios to avoid concentration within a single scenario template.
Shortcut and ambiguity checks: Check items: Randomized candidate order (correct answer positions uniformly distributed); Two-way balance of 'larger/closer' labels; Proportion of pixel area vs. real size conflict pairs ≥40% (C09); Center distance and surface distance answers derived from different sources (preventing mutual leakage); Question stems and media filenames do not contain numerical answers or coordinates; When C01-T01 and C04 reuse pairings within the same scene, answers are independently derived; Prohibit using hidden GT fields (camera pose tables, coordinates) as public conditions.
Public question sample: Example (no ground truth, fields follow question_spec structure): stem='Observe Figure 1 and Figure 2 (two camera views of the same office, with green boxes and IDs marking objects). Estimate the straight-line distance between the geometric centers of the "Office Desk" (03) and the "Bookshelf" (11) in meters.' context='The two images are from different positions of the same calibrated camera; IDs in the images only identify object identity.' conditions='The answer is the 3D Euclidean distance from center to center, in meters, rounded to one decimal place; do not convert from pixel distance.' options=[] response='Submit a numerical value with the unit m.' media_labels='Figure 1: Panoramic office view (with object ID boxes)', 'Figure 2: Side view (with object ID boxes)'; parameter_bindings are identical to the source parameters.

## Dataset Scale and Partitions

Target question count: 100
Partition strategy: Fixed partitioning by native scene: Office Workspace train, 4 questions per template, 40 total; Living/Guest Corner dev, 3 questions per template, 30 total; Reading/Tea Corner test, 3 questions per template, 30 total. 10 templates × 10 questions each, 100 total, seed=20261105. The same scene and its derived questions always remain in the original partition; do not rewrite source records or change assigned scene group partitions. Explicitly enable preserve_source_splits=true; input split=train serves only as the default partition for program questions without records. Mixed evaluation reports list actual question counts per partition; SFT includes only train questions, and mixed data does not output training_bundle. Sealed mode is not enabled this round. The historical estimate of ~34/33/33 from original hard scene requirements is retained; the actual question distribution of 40/30/30 and discrepancies are explained in the report.
Random seed: 20261105
Grouping unit: scene_group_id=scene-v1:<scene_id>; question pairs (same object pair, different templates) share underlying geometry but partitioning is determined by scene; balanced sampling of 4/3/3 per scene within each template.
Deduplication rule: The combination of (template_id, object set) is unique across the entire dataset; center distance and surface distance are allowed to coexist for the same object pair (different measurement definitions); rewritten questions are not generated (template is the protocol, no natural variants masquerading as new questions).
Distribution balance: Templates 10×10 strictly equal (remainder 0); Scene×Template 4/3/3; Numerical answer span quantile alignment (distance 0.3–4.5m uniform bucketing); Multiple choice correct option positions uniform; C09 reversal pairs ≥4 questions. Gaps recorded honestly: if a template cannot reach 10 questions due to exclusion rules, report actual production and reason, do not reallocate quota across templates.

## Scoring method and comparison

Per-template scoring:
  -
    Template: C01-T01
    Metric: MAE + accuracy within tolerance
    Unit: m
    Tolerance: tau=max(0.02, 0.05*|gt|); for near-zero values (|gt|<0.1m), only absolute error is considered.
    Aggregation method: Mean within template; overview does not average physical quantities across templates
  -
    Template: C01-T02
    Metric: MAE + accuracy within tolerance
    Unit: m
    Tolerance: tau=max(0.02, 0.05*|gt|); contact samples with 0 values use absolute error.
    Aggregation method: Mean within template
  -
    Template: C01-T03
    Metric: MAE + accuracy within tolerance
    Unit: m
    Tolerance: tau=max(0.02, 0.05*|gt|)
    Aggregation method: Mean within template
  -
    Template: C03-T01
    Metric: MAE + accuracy within tolerance (defined by central Euclidean distance)
    Unit: m
    Tolerance: tau=max(0.02, 0.05*|gt|)
    Aggregation method: mean within template; report off-axis angle buckets separately
  -
    Template: C04-T01
    Metric: Nearest object accuracy.
    Unit: %
    Tolerance: Unique nearest neighbor with a gap >0.15m from the second closest (not disclosed in the problem statement)
    Aggregation method: Accuracy; confusion report shows distance rank of incorrectly selected objects
  -
    Template: C04-T02
    Metrics: Exact ranking accuracy + mean Kendall tau-b
    Unit: Scale
    Tolerance: Strict total order; missing or duplicate items result in a score of 0 for the question
    Aggregation method: Mean of two metrics separately
  -
    Template: C05-T01
    Metric: Three-class accuracy (smaller/larger/same)
    Unit: %
    Tolerance: Labels are considered identical if |Δz|≤0.1m (rule disclosed in problem statement)
    Aggregation method: accuracy; report 'Same' class separately
  -
    Template: C07-T02
    Metric: MAE + accuracy within tolerance
    Unit: cm
    Tolerance: tau=max(1cm, 0.05*|gt|)
    Aggregation: Mean within template, bucketed by size
  -
    Template: C09-T01
    Metric: Comparison accuracy
    Unit: %
    Tolerance: Difference in longest edge between two objects ≥8% (guaranteed during generation)
    Aggregation method: Overall + 'pixel/real inversion' slices
  -
    Template: C11-T01
    Metrics: Integer precision + count error distribution
    Unit: count
    Tolerance: Exact match
    Aggregation method: Accuracy within template, error histogram
Missing and Invalid Responses: Missing/refused/malformed outputs: retain original output, score 0 for the item, and list error types separately in a diagnostic table excluded from capability averages.
Baseline comparison: Design three baselines (no model evaluation executed this time, only scorer and baseline definitions delivered with the dataset): random baseline (multiple-choice based on candidate count, numerical based on uniform sampling of GT±tau, ranking based on random permutation), center prior baseline (always answer the median distance to the scene center), depth image pixel baseline (estimate distance using single-view pixel size, verifying anti-shortcut design).
Model evaluation arrangement: This session only produces datasets and quality checks, without calling any unauthorized target model evaluation interfaces; scoring is executed by the delivered verifier during evaluation.

## Quality Check and Acceptance

-
  Check content: Each scene's captures/<scene>/scene_admission.json exists and passes enforcement (program submission precedes capture, policy source bound to this plan path)
  Pass threshold: admission has no errors; provenance.sources points to this save plan
  Failure handling: Correct the program based on specific admission issues, then re-preview and capture; for repeated execution failures, fix the execution layer first, retain existing files, and do not repeatedly request instructions due to fixed retry counts.
-
  Check content: scene_acceptance.json passed=true and includes per-image life review (object identity/scale/support/functional layout/clearance/material lighting six items, each referencing real views) and native collision settling receipt
  Pass threshold: passed=true, no unresolved high-severity issues; each revision corresponds to specific defects, retaining new actual collection and acceptance receipts.
  Failure handling: Read actual issues, apply targeted fixes, and recapture; verify support, functional orientation, living use, and circulation; address visual misjudgments using relevant camera positions and execution evidence, preserving real defects without substituting old pass records for new acceptance.
-
  Check content: The answer for each item in every question can be independently recomputed consistently by the program from evidence.json/authored geometry; model prediction fields must not appear in annotation records
  Pass threshold: Recalculation consistency 100%, dual-implementation deviation ≤1e-6
  Failure handling: Exclude the question and log the gap; re-derive after fixing the oracle.
-
  Check content: Actual question volume: template ×10, scenes ×(34,33,33), splits with no cross-region same-scene instances.
  Pass threshold: target 100; gaps must be listed per template with reasons
  Failure Handling: If exclusion causes a gap: report actual production truthfully (do not pad across templates), and specify quantity and reasons in the S5 report
-
  Check Content: Answer values/coordinates/internal IDs must not appear in stem, context, conditions, option text, or media filenames; 'same/equidistant' labels must not contain hints beyond hidden thresholds.
  Threshold pass: 0 hits from automated scan; 0 leaks in 10 manually sampled questions.
  Failure handling: Rewrite question wording and recheck; do not export if failed
-
  Check: For each question, verify that the referenced PNG exists, is decodable, has a resolution of at least 800×600, and that overlay markers align with the original capture canvas (projection boxes fall on objects).
  Pass threshold: 100% valid; alignment spot-check error ≤8px
  Failure handling: Re-render the media or exclude the question
-
  Check content: For each template, at least 1 question is manually verified against public real captures to ensure it can be answered solely using public information (no hidden GT used as a condition).
  Threshold passed: 10/10 templates passed
  Failure handling: Redo information design for all questions in this template; model APIs do not replace manual image inspection.
-
  Check content: scene_group_id corresponds one-to-one with split; derived files have no cross-region copies.
  Pass threshold: 0 violations
  Failure handling: Force regrouping or removal

## Five-Phase Execution Plan

-
  Stage: S1
  Action: Read scene selection and 267 template contracts, decompose 10 templates × 10 questions allocation and three-scene design, write this assessment document, save the plan, bind scene_selection input, and open the review window waiting for 5 minutes.
  Input: scene-library/selections/session-13742859....json, pipeline_catalog templates and protocols, scene-library/policy.json
  Output: Saved pipeline plan (path receipt for operations/<...>/plan.json) + this assessment
  Completion condition: Plan persisted and stage_review S1 approved or expired with no new instructions; do not claim any capture/question volume completion at this stage
-
  Stage: S2
  Action: Write and register SceneProgram based on complete summaries of the three scenes, using calibrated native assets to positively calculate functional orientations; preview validates real assets, supports, and collisions, then submit Isaac native capture, conduct life review per image combined with native receipt verification. If failed, make targeted revisions for specific defects and recapture; continue fixing under existing authorization, do not repeatedly request approval for fixed counts, do not repeat captures without substantive changes. Open a single five-minute user window only after actual acceptance of all three scenes is complete.
  Input: S1 planned scenes.designs and scene_brief; saved plan path used for provenance binding
  Output: captures/<scene>/ real-view view_*.png, evidence.json, scene_admission.json, scene_acceptance.json, USD exports; scene library registration records.
  Completion condition: 3 scenes have scene_acceptance.passed=true and evidence paths are persisted; failed scenes truthfully record gaps, and question quotas are redistributed to passed scenes (no cross-template reallocation)
-
  Stage: S3
  Execution action: Extract entity settled_center/world_transform/camera calibration and official dimensions from capture receipts, generate annotations table (objects+cameras+geometry); recompute GT with dual implementation; render public annotation media with numbered boxes and point markers
  Input: captures/<scene>/evidence.json, SceneProgram, native_assets dimension registry
  Output: annotations/ (objects/cameras/geometry jsonl), annotations/recompute_log.json, public media annotation PNG directory
  Completion criteria: Each acceptance scene has ≥12 fully annotated objects, 100% recomputation consistency, and passed media alignment spot checks.
-
  Stage: S4
  Execution actions: Generate items source JSON per question according to the template protocol (including answer/admission/parameters), write evidence JSONL (question_spec full fields + parameter_bindings consistent with parameters), and execute the pipeline's questions step (templates.produce protocol binding) and package step.
  Input: S3 annotations and media, 10 template contracts, dataset allocation table, seed=20261105
  Output: items/ source JSON×100, evidence/evidence.jsonl, questions.csv, dataset and package receipts from the pipeline run
  Completion condition: templates.produce and data.package steps status completed, per-template counts persisted; gaps reported truthfully
-
  Stage: S5
  Execution action: Execute all QG-* quality gates (scripts + manual review of representative questions per template), generate coverage/leakage/partition/media check reports and final delivery report, open S5 review window.
  Input: package artifacts, QC check scripts, sampling checklist
  Output: qc/*.json|md, report.md final delivery report (including actual production statistics, gaps, and acceptance evidence paths).
  Completion criteria: QG-GT-PROVENANCE/QG-NOLEAK/QG-MEDIA/QG-SPLIT all green, QG-COVERAGE reports actual production vs 100; delivery statement based solely on persisted evidence.

## Deliverables and Acceptance Criteria

Deliverables:
  -
    Stage: S1
    Format: JSON
    Content: Complete evaluation document, template assignment, scene brief
  -
    Stage: S2
    Format: png+json
    Content: Real captured images, native physical receipts, and six-item per-image life review conclusions; review window directly displays real photos.
  -
    Stage: S3
    Format: jsonl + json
    Content: Full-object geometric annotation, camera calibration, and consistency records for dual-implementation GT recomputation
  -
    Stage: S4
    Format: csv+jsonl
    Content: 100-item question ledger (template/scenario/split/output contract; answer column present only in authority-side files, excluded from public CSV), protocol binding evidence, per-question source records
  -
    Stage: S5
    Format: directory + md + json
    Content: Public question package (media + question text + answer interface), private authority (GT/tolerance/hash), quality gate report, final delivery report
Delivery Acceptance: Acceptance entry point = stage_review, displaying persisted artifacts in five windows + QG result table in report.md. Delivery is declared only when acceptance passes for all 3 scenarios, GT recalculation is 100%, and leak/media/partition scans show 0 violations. Question volume is reported based on actual production (target 100). Any failed items are listed as gaps rather than silently downgraded.

## Risks and Pending Issues

-
  Risks or Limitations: Desktop Isaac queue congestion or worker exit causing capture timeout/interruption
  Impact: S2 latency, delivery of question volume delayed
  Response strategy: Capture jobs are resumed using the same request_key; execution failures do not consume the design revision budget; during waiting periods, complete S3 generators and QC scripts first.
  Status: Pending observation
-
  Risk or Limitation: The real asset library is limited to office categories (no beds/kitchens), restricting indoor diversity
  Impact: Scene semantic distribution leans towards office/living; indoor coverage excludes bathrooms and kitchens
  Mitigation strategy: Maximize layout differences using three functional roles; declare coverage boundaries in the report; do not introduce unregistered external asset paths
  Status: Accepted, written into coverage scope declaration
-
  Risk or limitation: Surface minimum spacing (C01-T02) using AABB analytical solutions exhibits conservative bias for non-convex furniture (chair legs, lamp shades).
  Impact: Some question GT overestimates gaps
  Mitigation: Use only convex-body resolvable object pairs for this question, or switch to collision hull spacing; remove indeterminate questions and log gaps without lowering standards
  Status: Pairwise verification during generation
-
  Risks or limitations: Some templates have fewer than 10 questions due to exclusions (penetration/equidistance/occlusion).
  Impact: Actual production < 100
  Mitigation: Redundant design of object-candidate pairs (≥18 candidate pairs per template); if still insufficient, report actual production and reasons truthfully
  Status: Quota protection design, pending execution verification
-
  Risk or Limitation: Network timeout in per-image life review model
  Impact: Stalling in the acceptance phase
  Response strategy: Use spatialforge_retry only for transmission failures during the review stage to retry the same frozen capture, ≤2 times, without consuming design revisions; quality failures require fixing the program and recapturing.
  Status: Plan ready
-
  Risks or limitations: Planned thresholds (tau, 0.12m rank interval, etc.) not calibrated or frozen by empirical testing
  Impact: Scoring tolerance may be too loose/tight
  Mitigation: Explicitly publish tolerance_config with package at delivery and mark as design initial values in report, freeze before formal evaluation
  Status: Pending confirmation

## Specific fixes for this round

Monitor fronts face their respective operators; office chairs face monitors or work areas; lounge chairs face the coffee table; the north wall sofa faces the room. Calculate actual yaw using the calibrated front of native assets. Move the potted plant in the reading area to the east side of the reading chair, with a center-to-center distance of 1.2 m, preserving the aisle. This step only corrects identified functional orientations, positions, and summary contradictions; new scenes require re-native capture and acceptance, as old passing receipts do not substitute for new versions. Open a single five-minute user window only after each stage is actually completed.

```assessment-yaml
{
  "schema": "spatialforge.assessment/v1",
  "title": "Production Plan for Indoor Scene Spatial Understanding Evaluation Set (Office, Living, Reading roles, 100 questions)",
  "summary": "This plan targets three newly constructed indoor simulation scenes (office workspace, living reception corner, reading tea corner), producing 10 questions for each of the 10 precise measurement templates from the 89-task/267-template catalog, totaling 100 questions. These cover four indoor spatial capabilities: distance perception, size perception, camera-reference depth comparison, and conditional counting. All ground truths derive exclusively from official asset measurements, SceneProgram authored geometry, and Isaac collection receipts (post-settling entity centers/poses). Public media consists of annotated versions of real captured images, with questions designed not to leak answers. Scene selection constraints: `selected_scenes` is empty and `allow_new_scenes=true`, so this plan references no historical scenes or their derivatives. Reuse of deleted cube/geometric box replacement scenes and their derivatives from the scene library `policy.json` is strictly prohibited. Execution is divided into five stages: S1 Planning, S2 Scene Collection and Acceptance, S3 Annotation and Ground Truth, S4 Template-based Question Generation, and S5 Quality Inspection and Packaging. Each stage produces verifiable artifacts on disk and awaits user review.",
  "objectives": [
    {
      "id": "OBJ-DIST",
      "capability": "N01 Distance Perception (Inter-entity and Camera Reference Frame)",
      "research_question": "When the model under test only sees multi-view real photos with scale cues, can it correctly estimate the distance between object geometric centers, the minimum surface distance, the distance from objects to marker points, and correctly compare optical axis depths in the camera coordinate system?",
      "success_criterion": "Design goal: All 60 questions across six templates for C01/C03/C04/C05 satisfy information firewall and protocol binding; numerical questions report accuracy within tolerance tau=max(0.02m, 0.05*|gt|) and MAE; comparison/ranking questions report accuracy and Kendall tau.",
      "exclusions": "Do not measure real robot operation success rates, do not measure dynamic kinematics (no C43/C44 temporal questions), and do not generate absolute distance questions from single scale-less RGB images (prohibited by protocol)."
    },
    {
      "id": "OBJ-SIZE",
      "capability": "N02 Size-aware",
      "research_question": "Given calibrated multi-view images and object ID markers, can the model under test correctly estimate the longest edge of the object's local bounding box (in cm) and correctly compare the true lengths of two objects under perspective differences?",
      "success_criterion": "Design goal: 20 questions total for C07-T02 and C09-T01; length questions scored with tau=max(0.005m, 0.05*|gt|); comparison questions ensure both objects have same-dimension definitions and are non-equal length, including near-far pairing interference where pixel size contradicts real length.",
      "exclusions": "Do not measure world-axis AABB dimensions (listed separately from local axes); do not measure sub-millimeter thickness for thin-plate samples."
    },
    {
      "id": "OBJ-COUNT",
      "capability": "Conditional object count (C11, associated with N10/N11)",
      "research_question": "Can the model under test correctly deduplicate and count in a calibrated indoor scene using the predicate 'distance to anchor center ≤ given radius'?",
      "success_criterion": "Design goal: C11-T01 consists of 10 questions; integer precision and absolute count error; boundaries include ≤, anchor itself is not counted; radius bins are chosen away from actual distance values to eliminate boundary ambiguity.",
      "exclusions": "Do not test cross-view identity correspondence inference (C11-T03 not selected), do not test occlusion ratio threshold-based counting."
    }
  ],
  "coverage": [
    {
      "objective_id": "OBJ-DIST",
      "template_id": "C01-T01",
      "count": 10,
      "difficulty": "Medium: Mixed center distances 0.4–3.5 m, including occluded and off-axis samples",
      "conditions": "Calibrate multi-view real captures (two different camera positions from the same camera, or a single image containing ground scale and known furniture scale cues); mark objects with green boxes and IDs; declare metric units and center distance definitions.",
      "selection_reason": "3D center distance is the primary metric variant for N01, with a template-based program generator; rich indoor furniture pairs, with a baseline of 10 evenly distributed questions."
    },
    {
      "objective_id": "OBJ-DIST",
      "template_id": "C01-T02",
      "count": 10,
      "difficulty": "Medium-High: Surface spacing 0.03–1.2 m, excluding penetrating and non-horizontal pairs.",
      "conditions": "Same as above; surface nearest points are solved by authored mesh/analytical AABB nearest-point programs; cases with zero contact are excluded from questions.",
      "selection_reason": "Report surface distance and center distance separately; this is a core confusion item for distance perception; includes program generator"
    },
    {
      "objective_id": "OBJ-DIST",
      "template_id": "C01-T03",
      "count": 10,
      "difficulty": "Medium: Mark points at ground cross markers or table corners; draw P markers on public media",
      "conditions": "Points must be 3D-locatable and marked in the public image; units in meters; do not treat path length as the answer.",
      "selection_reason": "Assessment point - object distance generalization; template includes program generator, GT provided directly from authored coordinates"
    },
    {
      "objective_id": "OBJ-DIST",
      "template_id": "C03-T01",
      "count": 10,
      "difficulty": "Medium: Camera optical center to object center 1.0–4.5 m, covering various off-axis angles.",
      "conditions": "Collection receipts provide calibrated camera matrices for each viewpoint (externally declare only 'calibrated camera' without leaking numerical poses); inputs are scaled; objects have unique IDs.",
      "selection_reason": "Distance measurement in the camera reference frame is a fundamental operation for indoor spatial understanding; no procedural generator is used, as the program oracle binds evidence from the simulation camera and entity centers."
    },
    {
      "objective_id": "OBJ-DIST",
      "template_id": "C04-T01",
      "count": 10,
      "difficulty": "Easy: 4–6 candidate objects, distance difference between nearest and second-nearest > 0.15 m",
      "conditions": "Unify center distance definition; anchor points marked by ID; all candidates visible in the same media",
      "selection_reason": "The nearest object to the anchor is the primary test variant for N01/N11 relationship discrimination; includes a procedural generator"
    },
    {
      "objective_id": "OBJ-DIST",
      "template_id": "C04-T02",
      "count": 10,
      "difficulty": "Medium: Full ranking of 4–5 objects, adjacent rank difference > 0.12 m, excluding equidistant cases",
      "conditions": "Strict sorting, output ID sequence; evaluate only full sequence and Kendall tau, not just the first rank.",
      "selection_reason": "Full ranking distinguishes ranking shortcuts better than binary choice; includes a procedural generator."
    },
    {
      "objective_id": "OBJ-DIST",
      "template_id": "C05-T01",
      "count": 10,
      "difficulty": "Easy: Output 'smaller/larger' only if optical axis depth difference ≥0.25 m; judge as 'same' if |Δz|≤0.1 m (this tolerance is included in the problem conditions)",
      "conditions": "Both targets are in front of the camera with centers within the frame; coordinate system is camera optical axis z (meters), declared in question conditions",
      "selection_reason": "Separation of optical axis depth and Euclidean distance metrics is a primary test slice required by the protocol"
    },
    {
      "objective_id": "OBJ-SIZE",
      "template_id": "C07-T02",
      "count": 10,
      "difficulty": "Medium: Longest side 20–222 cm, including rotated objects (yaw declared)",
      "conditions": "Longest side of the local bounding box; unit: centimeters; the object's local axis definition is provided with axial diagrams in the public calibration card along with authored metadata.",
      "selection_reason": "Dimension-aware primary test variant, directly bound to real asset measurements; avoid world-axis AABB shortcuts"
    },
    {
      "objective_id": "OBJ-SIZE",
      "template_id": "C09-T01",
      "count": 10,
      "difficulty": "Medium-Hard: At least 4 questions involve near-far pairings where pixel size and real length ordering are reversed.",
      "conditions": "Compare along the same dimension (longest edge); two objects are not equal length (difference ≥8%); multi-view provides scale cues",
      "selection_reason": "Perspective interference is a key difficulty axis in the N02 protocol, easily constructed in indoor scenes"
    },
    {
      "objective_id": "OBJ-COUNT",
      "template_id": "C11-T01",
      "count": 10,
      "difficulty": "Medium: Radius tiers 0.8/1.2/1.8/2.4 m; boundary distance and radius difference >0.15 m",
      "conditions": "Center distance predicate, anchors excluded, universe is all static entities in the scene (public images include panoramic views for verification)",
      "selection_reason": "Condition counting directly tests scene-level spatial integration; integer answers provide the clearest dependency on GT"
    }
  ],
  "scenes": {
    "source_policy": "n`selected_scenes` is empty and `allow_new_scenes=true` for this session: do not reference any historical scenes/task_ids/revisions; all three scenes are newly created in this session and registered in `scene-library/catalog.json` after passing collection acceptance. The deletion list in the scene library `policy.json` (cube and geometric box replacement scenes and their derived artifacts) is not reusable. Default to using identifiable furniture assets from Isaac official libraries; do not enable any simplified geometry exceptions (empty `geometry_exceptions` declares: this plan contains no simplified geometry experiments).",
    "selection_path": "/home/maqiang/GitHub/SpatialForge/scene-library/selections/session-13742859-5f94-4ca8-ab53-2ffc86ae2e12.json",
    "selected_scenes": [],
    "allow_new_scenes": true,
    "target_scene_count": 3,
    "designs": [
      {
        "id": "design-office-work",
        "name": "Office work area (sf_office_work_area)",
        "purpose": "Handles distance, size, camera reference frame, and counting measurements in office scenarios; one project per scene, providing train split questions for C01/C03/C04/C05/C07/C09/C11.",
        "layout": "6.0×5.0×2.8 m rectangular room with four solid walls, floor, and ceiling; a 3 m modular window embedded in the south wall provides a sense of skylight direction; office desk centered against the north wall, office chair facing the desk with legroom; bookcase against the west wall, filing cabinet against the east wall, water dispenser in the southeast corner, potted plant in the corner by the window, and trash bin within reach beside the desk. Circulation: ≥0.9 m passage from the east circulation band to the desk front.",
        "objects": "office_desk, office_chair, office_monitor, office_bookcase, office_file_cabinet, office_lamp, office_plant, office_water_cooler, office_book×3, mug×2, bin, plus authored wall/floor/ceiling composite and office_window; small objects (mugs, books, pen holders/bins) placed on desk/cabinet top support surfaces, with dynamic mass and friction declared per synthetic priors.",
        "cameras": "view_0 panoramic diagonal camera (covering ≥12 objects), view_1 lateral camera (forming a baseline with view_0 for multi-view scale recovery), view_2 desktop close-up (monitor/mug/books), view_3 bookshelf-file cabinet side close-up; all are calibrated cameras, with horizontal FOV recorded in the capture receipt via focal/aperture. The same native capture adds view_4–view_7 lateral and overhead views to expose object surfaces requiring measurement; each camera reads its actual RenderProduct full optical and readout parameters, K, metric optical axis depth, and instance masks, preserving the original view_0–view_3. Admission is granted only if the target quantities can be reconstructed from public inputs and meet scoring tolerances.",
        "variation": "Variation dimensions relative to the other two scenes: furniture category combination (office type), object count 16, anchor candidates (desk, cabinet, camera position); object spacing and angles use yaw distribution of 15 degrees or more to avoid axial shortcuts.",
        "artifact": "scenes/sf_office_work_area.scene_program.json → captures/sf_office_work_area/ (real captures view_*.png, evidence.json, scene_admission.json, scene_acceptance.json, USD export)",
        "summary": "This is a simulated room for single-person daily office use, designed to measure model capabilities in distance, size, and counting within an office environment. The room measures 6.0×5.0 meters with a height of 2.8 meters, enclosed by wood flooring (wood_laminate texture), four solid walls, and a ceiling. A 3-meter modular window embedded in the south wall provides directional daylight, combined with top area lighting to ensure all furniture is identifiable in real captures. An office desk is centered against the north wall, with a monitor (centered, facing the chair) and two mugs (left side, front edge) placed on the surface; the monitor is realistically supported by the desk. The official laptop asset appears as a 1.9 cm thin plate in real captures and is indistinguishable, so it has been removed from the soft design (not a hard user requirement). An office chair is positioned in the seating area in front of the desk, facing the monitor screen with legroom preserved; screen orientation corresponds to the office chair, with functional orientations calculated based on the calibrated front of native assets and target positions. A bookshelf stands against the west wall (shelves left empty to accurately reflect verifiable support surfaces); three book items are placed vertically on the left corner of the desk, the front edge of the desk, and the top of the filing cabinet. A filing cabinet is placed on the east wall, with a group of books placed vertically in the center of its top. A desk lamp is moved to the right end of the desk surface for reading and writing illumination. A water dispenser is placed against the wall in the southeast corner, positioned to avoid blocking the window. A potted plant is placed in the corner by the window. A storage bin is placed on the floor beside the desk. A continuous pathway is formed from the east-side circulation band to the front of the desk, with a minimum clear width of 0.9 meters; cabinet door opening directions do not conflict with chair positions. All large items are static; small items have mass and friction priors. Post-settling centers are provided by the simulation receipt, serving as the dual source for public media markers and ground truth.",
        "hard_requirements": [
          "Indoor scenes with realistic, recognizable assets; replacing furniture with cubes/geometric boxes is prohibited (see deletion list in scene-library policy.json).",
          "Target question count: 100; this scenario accounts for approximately 34 questions in the train partition",
          "GT is derived solely from official asset measurements, SceneProgram authored geometry, and Isaac simulation capture receipts; model predictions must not serve as GT",
          "Public problems do not leak answers; single scale-less RGB images do not generate absolute distance questions"
        ],
        "object_roles": [
          {
            "object_id": "floor_a",
            "role": "Room floor, supports all furniture, world Z=0 reference plane"
          },
          {
            "object_id": "wall_n_a",
            "role": "North wall, boundary against which the office desk is placed"
          },
          {
            "object_id": "wall_s_a",
            "role": "South wall, embedded modular window, defines daylight direction"
          },
          {
            "object_id": "wall_w_a",
            "role": "West wall, bookcase against"
          },
          {
            "object_id": "wall_e_a",
            "role": "East wall, filing cabinet against it, leaving an entry passage"
          },
          {
            "object_id": "ceiling_a",
            "role": "Ceiling, enclosed indoor volume"
          },
          {
            "object_id": "window_s_a",
            "role": "South window, real window asset, provides scale and orientation cues"
          },
          {
            "object_id": "desk_a",
            "role": "Main office desk, centered on the north wall, desktop height approx. 0.76 m, supporting the monitor/book group/two mugs"
          },
          {
            "object_id": "chair_a",
            "role": "Office chair in the seating area in front of the desk, facing the monitor with legroom; functional orientation verified by new collection."
          },
          {
            "object_id": "monitor_a",
            "role": "Monitor, centered on the desk facing the chair"
          },
          {
            "object_id": "mug_a1",
            "role": "Mug, accessible on left side of desk"
          },
          {
            "object_id": "mug_a2",
            "role": "Mug, near the aisle side of the table edge"
          },
          {
            "object_id": "bookcase_a",
            "role": "Bookshelf, against the west wall, books inside compartments"
          },
          {
            "object_id": "books_a1",
            "role": "Book group, vertically placed at the left corner of the desk"
          },
          {
            "object_id": "books_a2",
            "role": "Book group, vertically centered on top of file cabinet"
          },
          {
            "object_id": "books_a3",
            "role": "Single book, vertically placed at desk front edge, verify thickness direction"
          },
          {
            "object_id": "filecab_a",
            "role": "File cabinet, against east wall, book group on top"
          },
          {
            "object_id": "lamp_a",
            "role": "Desk lamp, right end of desk surface, reading and writing illumination"
          },
          {
            "object_id": "cooler_a",
            "role": "Water dispenser, southeast corner without blocking window"
          },
          {
            "object_id": "plant_a",
            "role": "Potted plant, window-side corner, defines soft zone"
          },
          {
            "object_id": "bin_a",
            "role": "Storage bin, on the floor beside the desk, within reach"
          }
        ],
        "relations": [
          {
            "source": "desk_a",
            "type": "supported_by",
            "target": "floor_a",
            "description": "Four legs on the floor against the north wall, main working surface."
          },
          {
            "source": "chair_a",
            "type": "facing",
            "target": "desk_a",
            "description": "Sit at the corresponding desk, facing the monitor directly while maintaining leg clearance, verified as usable via new collection checks."
          },
          {
            "source": "monitor_a",
            "type": "supported_by",
            "target": "desk_a",
            "description": "Base rests on desktop, oriented towards chair position"
          },
          {
            "source": "mug_a1",
            "type": "supported_by",
            "target": "desk_a",
            "description": "Dynamic small items; settling confirmed by simulation receipt contact"
          },
          {
            "source": "mug_a2",
            "type": "supported_by",
            "target": "desk_a",
            "description": "Same as above, position separated from mug_a1 to facilitate counting and sorting"
          },
          {
            "source": "books_a3",
            "type": "supported_by",
            "target": "desk_a",
            "description": "Flat stacking, verify thickness direction."
          },
          {
            "source": "bookcase_a",
            "type": "supported_by",
            "target": "floor_a",
            "description": "Placed against the west wall, with real shelf boards in the cabinet"
          },
          {
            "source": "books_a1",
            "type": "supported_by",
            "target": "desk_a",
            "description": "Book group placed vertically at the left corner of Desk 1, supported by the desk surface"
          },
          {
            "source": "books_a2",
            "type": "supported_by",
            "target": "filecab_a",
            "description": "Book group placed vertically on the center of the filing cabinet top, proportions coordinated with the cabinet"
          },
          {
            "source": "lamp_a",
            "type": "supported_by",
            "target": "desk_a",
            "description": "The desk lamp base rests on the right end of the office desk surface, with its height aligned with the monitor"
          },
          {
            "source": "filecab_a",
            "type": "near",
            "target": "wall_e_a",
            "description": "Against the east wall, door opening direction avoids chair position."
          },
          {
            "source": "cooler_a",
            "type": "near",
            "target": "wall_e_a",
            "description": "Southeast corner pickup point, not blocking the window"
          },
          {
            "source": "plant_a",
            "type": "supported_by",
            "target": "floor_a",
            "description": "Window-side corner, defines traffic flow"
          },
          {
            "source": "bin_a",
            "type": "near",
            "target": "desk_a",
            "description": "0.5 m from the table on the floor, for easy access"
          },
          {
            "source": "window_s_a",
            "type": "mounted_to",
            "target": "wall_s_a",
            "description": "Embedded in the south wall opening plane"
          }
        ],
        "physical_assumptions": [
          "Static furniture parts mass_kg=0 (static), their position is the authored pose, collision bodies provided by native USD geometry",
          "Mug 0.35 kg, single book 0.4 kg, book set 2.0 kg, storage box 0.5 kg; static friction 0.45 and kinetic friction 0.38 are synthetic priors; contact and settling are based on this native collection receipt, with no claim of real-world measurement.",
          "The desk lamp is a static ornament on the right end of the office desk surface, supported by the desk; tipping dynamics are not tested.",
          "Walls/floor/ceiling are explicit authored geometry, support=ground is positioned only relative to Z=0, ground is provided by the floor_a entity"
        ]
      },
      {
        "id": "design-lounge-meeting",
        "name": "Living meeting corner (sf_lounge_meeting_corner)",
        "purpose": "Meeting/relaxation indoor layout, testing the same batch of templates in spaces dominated by soft furniture; accounts for approximately 33 questions in the dev partition.",
        "layout": "5.6×4.8×2.8 m room; sofa against the north wall, two armchairs on the east and west sides facing the coffee table, forming a conversational cluster; rug centered to define the activity area, with two mugs and a closed book on the coffee table; bookshelf on the west wall, sideboard on the east wall (file_cabinet reused as sideboard), lamp on the sideboard, potted plant in the south window corner, bin beside the sofa. Circulation: ≥1.0 m clearance from the south entrance to the outer edge of the cluster, ≥0.45 m legroom in front of chairs. Potted plant moved to floor center (1.50,-1.55) m, sized to avoid the east baseboard, sideboard, books on top of the cabinet, and seats; main south circulation path preserved.",
        "objects": "office_sofa, office_armchair×2, office_coffee_table, office_bookcase, office_file_cabinet, office_lamp, office_plant, office_window, mug×2, office_book×2, bin, rug (fabric texture composite, thickness 1.5 cm) + walls/floor/ceiling.",
        "cameras": "view_0 panoramic (south-to-north including enclosed areas), view_1 low-angle oblique (enhancing near-far object perspective difference for C09 inversion pairing), view_2 coffee table close-up, view_3 sofa-bookshelf lateral close-up. The same native capture session added view_4–view_7 lateral and overhead views to expose object surfaces requiring measurement; each camera position reads its actual RenderProduct full optical and readout parameters, K, metric optical axis depth, and instance masks, preserving original view_0–view_3. Admission only if target quantities are reconstructable from public inputs and meet scoring tolerances.",
        "variation": "Object count 15; soft furniture with similar volumes creates harder size comparisons; anchor candidates are the coffee table center and sofa.",
        "artifact": "scenes/sf_lounge_meeting_corner.scene_program.json → captures/sf_lounge_meeting_corner/",
        "summary": "This is a living room simulation space for three to four people to converse, drink tea, and browse books, used to measure model spatial judgment in soft furniture environments. The room measures 5.6×4.8 meters with a height of 2.8 meters, enclosed by wooden flooring and light-colored walls. A full-width 3-meter modular window on the south wall introduces daylight, illuminating the entire space along with top area lights. A two-seater fabric sofa is placed against the north wall, with four legs on the floor and 5 cm installation clearance from the wall. One single-seater armchair is placed on each of the east and west sides, both facing the rectangular coffee table in the center of the room. Approximately 0.45 meters of legroom is left between the chairs and the coffee table, forming a circulation path for seated conversation. A wool-textured carpet is laid flat in the center, with the coffee table on top. Two mugs and one upright book are placed on the table surface, supported by the table and awaiting settling verification. A bookshelf stands against the west wall (with empty shelves to ensure verifiable support). A desk lamp is placed on the sideboard against the east wall, with a height of approximately 1.85 meters within reach. A potted plant is placed inside the south window, slightly to the east at (1.50, -1.55) meters, ensuring the entire plant's leaves avoid the east wall baseboard, sideboard, and its book group. A storage bin is placed on the floor beside the sofa. The guest seating faces the coffee table; the sofa faces south with its back against the north wall. Circulation paths are retained outside the seating area, with clearances verified by new collection and floor plan checks; installation clearance behind the sofa is not considered a passage. Large items are static; mugs and books are dynamic, with mass and friction as synthetic priors. Final contact and position are determined by simulation collection receipts. Two additional area lights are added to the ceiling above the seating area to fill shadows; supplemental lighting must be genuinely included in the generation program's light list, with exposure and material identifiability reviewed per image.",
        "hard_requirements": [
          "Indoor scene with realistic, identifiable assets; geometric boxes must not replace furniture.",
          "Handles approximately 33 questions in the dev partition; GT derived solely from official sources/programs/simulations",
          "Enclosure orientation and aisle clearance are verifiable in real captures; armchairs must be upright and facing the coffee table.",
          "Public questions do not leak answers"
        ],
        "object_roles": [
          {
            "object_id": "floor_b",
            "role": "Ground, supporting all furniture"
          },
          {
            "object_id": "wall_n_b",
            "role": "North wall, sofa against it"
          },
          {
            "object_id": "wall_s_b",
            "role": "South wall, full-width window"
          },
          {
            "object_id": "wall_w_b",
            "role": "West wall, bookcase against"
          },
          {
            "object_id": "wall_e_b",
            "role": "East wall, sideboard against it"
          },
          {
            "object_id": "ceiling_b",
            "role": "Ceiling, enclosed indoor volume"
          },
          {
            "object_id": "window_s_b",
            "role": "South window, primary lighting and scale cues."
          },
          {
            "object_id": "sofa_b",
            "role": "Two-seater sofa, centered on north wall, primary seating"
          },
          {
            "object_id": "armchair_b1",
            "role": "Armchair, facing coffee table from the west"
          },
          {
            "object_id": "armchair_b2",
            "role": "Armchair, east side facing the coffee table, forming a mirrored enclosure with b1"
          },
          {
            "object_id": "coffee_table_b",
            "role": "Coffee table, center of enclosure, surface holds cups and books"
          },
          {
            "object_id": "rug_b",
            "role": "Carpet, defining the conversation activity area, 1.5 cm thin slab with realistic thickness"
          },
          {
            "object_id": "mug_b1",
            "role": "Mug, on coffee table surface"
          },
          {
            "object_id": "mug_b2",
            "role": "Mug, on the other side of the coffee table surface"
          },
          {
            "object_id": "book_b1",
            "role": "Book, standing upright on coffee table surface"
          },
          {
            "object_id": "bookcase_b",
            "role": "Bookcase, against west wall"
          },
          {
            "object_id": "book_b2",
            "role": "Book group, placed vertically on the side table next to the lamp"
          },
          {
            "object_id": "sidecab_b",
            "role": "Sideboard (file cabinet asset), east wall, lamp on top"
          },
          {
            "object_id": "lamp_b",
            "role": "Desk lamp, on top of the side cabinet, for reception lighting"
          },
          {
            "object_id": "plant_b",
            "role": "Potted plant, south window corner"
          },
          {
            "object_id": "bin_b",
            "role": "Storage bin, floor beside sofa"
          }
        ],
        "relations": [
          {
            "source": "sofa_b",
            "type": "near",
            "target": "wall_n_b",
            "description": "Leave 5 cm margin against north wall, front facing south"
          },
          {
            "source": "armchair_b1",
            "type": "facing",
            "target": "coffee_table_b",
            "description": "Facing the coffee table from the west, leave 0.45 m of legroom in front of the chair."
          },
          {
            "source": "armchair_b2",
            "type": "facing",
            "target": "coffee_table_b",
            "description": "Facing the coffee table from the east, enclosing with b1"
          },
          {
            "source": "coffee_table_b",
            "type": "supported_by",
            "target": "rug_b",
            "description": "Four corners rest on the carpet plane; the 1.5 cm carpet lift is confirmed by the settlement receipt."
          },
          {
            "source": "mug_b1",
            "type": "supported_by",
            "target": "coffee_table_b",
            "description": "Dynamic object on the surface, contact after settling"
          },
          {
            "source": "mug_b2",
            "type": "supported_by",
            "target": "coffee_table_b",
            "description": "Other side of the surface, clear spacing"
          },
          {
            "source": "book_b1",
            "type": "supported_by",
            "target": "coffee_table_b",
            "description": "A single book standing upright on the coffee table surface, supported by the table"
          },
          {
            "source": "book_b2",
            "type": "supported_by",
            "target": "sidecab_b",
            "description": "Book group vertical on side cabinet top, adjacent to lamp, supported by cabinet"
          },
          {
            "source": "lamp_b",
            "type": "supported_by",
            "target": "sidecab_b",
            "description": "Placed on cabinet top; position and orientation match declared usage function"
          },
          {
            "source": "sidecab_b",
            "type": "near",
            "target": "wall_e_b",
            "description": "Against east wall, drawer opening direction avoids aisle"
          },
          {
            "source": "bookcase_b",
            "type": "near",
            "target": "wall_w_b",
            "description": "Placed against the west wall on the floor; position and orientation match the declared usage function"
          },
          {
            "source": "rug_b",
            "type": "supported_by",
            "target": "floor_b",
            "description": "Tiled floor, position and orientation consistent with declared usage function"
          },
          {
            "source": "plant_b",
            "type": "near",
            "target": "window_s_b",
            "description": "Floor-standing inside the south window, slightly east; whole plant separated from east baseboard, side cabinet, and book group on cabinet top; does not block main south traffic flow."
          },
          {
            "source": "bin_b",
            "type": "near",
            "target": "sofa_b",
            "description": "Sofa armrest side, convenient access"
          },
          {
            "source": "window_s_b",
            "type": "mounted_to",
            "target": "wall_s_b",
            "description": "Embedded in the south wall, position and orientation consistent with declared usage function"
          }
        ],
        "physical_assumptions": [
          "Sofa/armchair/coffee table/cabinet static (native USD collision bodies, mass_kg=0)",
          "Mug 0.35 kg, single book 0.4 kg, book set 2.0 kg, storage box 0.5 kg; static friction 0.45 and kinetic friction 0.38 are synthetic priors; contact and settling are based on this native collection receipt, with no claim of real-world measurement.",
          "The carpet is a static thin plate, declaring a real thickness of 1.5 cm, without claiming fabric deformation.",
          "Lighting is a rendering prior, adjusted based on newly collected object identifiability; do not claim measured illuminance or optical calibration."
        ]
      },
      {
        "id": "design-study-pantry",
        "name": "Study pantry corner (sf_study_pantry_corner)",
        "purpose": "Hybrid study/tea function zone, providing spacing distribution for the third object group; accounts for approximately 33 questions in the test partition (sealed for future freezing).",
        "layout": "5.4×4.6×2.8m room; two office desks placed side-by-side along the north wall, spaced 30cm apart, each with a swivel chair facing its respective work target. Two bookcase groups on the east wall open towards the interior; a file cabinet on the west wall serves as storage, with only one storage box on top, and a water dispenser located approximately 0.9m north of the cabinet. Two mugs and two book sets are placed on the desks, with a desk lamp in the front-right area of the left desk. A reading chair under the south window faces the room interior, with a potted plant 1.2m center-to-center to its east. Circulation is arranged on the sides and center, with continuous clear width of at least 0.75m on the east side; do not treat the installation gap behind the reading chair as a passage.",
        "objects": "office_desk×2, office_chair×2, office_bookcase×2, office_monitor×1, office_file_cabinet, office_water_cooler, office_lamp, office_plant, office_window, office_armchair (window-side reading chair), mug×2, bin×1, office_books×2.",
        "cameras": "view_0 panorama, view_1 diagonal high angle, view_2 pantry corner close-up, view_3 bookshelf wall close-up. Add view_4–view_7 lateral and overhead angles in the same native capture to expose object surfaces requiring measurement; for each camera, read its real RenderProduct full optical and readout parameters, K, metric optical axis depth, and instance masks, retaining original view_0–view_3. Admit only if public inputs can reconstruct target quantities within scoring tolerance.",
        "variation": "Object count 18 (max), dual desk/chair same-model objects test identity deduplication and counting; mixed flat and vertical books on cabinet top test thickness/length dimension confusion.",
        "artifact": "scenes/sf_study_pantry_corner.scene_program.json → captures/sf_study_pantry_corner/",
        "summary": "This is a small simulated room combining office, reading, and hydration functions for two to three people, providing conditions for counting and identity deduplication of multiple instances of the same model for evaluation. The room measures 5.4×4.6 meters with a height of 2.8 meters, featuring wood flooring, light-colored walls, and a 3-meter modular window embedded in the south wall. Two office desks are placed side by side on the north wall with a 30 cm gap between them; each desk is equipped with a swivel chair and legroom. The left chair faces its corresponding monitor, with the monitor screen facing the left chair; the right chair faces the right desk workspace, with orientations calculated based on the calibrated front of native assets. There are exactly two mugs, each placed within reach on a desk surface; two groups of books are placed on the left side of each desk. The right desk already contains books and a mug, and occlusion from a single viewpoint does not imply emptiness. A desk lamp is placed in the right-front area of the left desk, supported by the desk surface and offset from the monitor and book groups. Two adjacent bookshelves are on the east wall, with openings facing the interior and empty shelves to ensure verifiable support. A filing cabinet on the west wall is used for daily storage, with only one storage box on top; the cabinet top serves as a storage surface, not a food preparation area. A water dispenser is placed against the wall approximately 0.9 meters north of the cabinet. A reading armchair is placed under the window, slightly to the west, with its back facing the south window and front facing the room interior, leaving approximately 0.3 meters of installation clearance behind it; circulation is arranged along the sides and center of the room. A potted plant is moved to the east of the reading chair, with a center-to-center distance of 1.2 meters; the continuous passage on the east side has a minimum clear width of 0.75 meters, verified by final collection checks. Large items are static; mugs, books, and storage boxes have synthetic mass and friction. Final contact, pose, and center positions are determined by the new simulation settling receipt; public media markers and ground truth share the same source.",
        "hard_requirements": [
          "Indoor scene with realistic, identifiable assets; geometric boxes must not replace furniture.",
          "Accounts for approximately 33 questions in the test split; questions from the same scenario must remain in the same split, prohibiting cross-split leakage.",
          "GT is derived solely from official sources, programs, or simulations; identical dual-desk/dual-chair setups must be distinguishable by persistent IDs.",
          "Public questions do not leak answers"
        ],
        "object_roles": [
          {
            "object_id": "floor_c",
            "role": "Floor, supporting all furniture and serving as the height reference plane"
          },
          {
            "object_id": "wall_n_c",
            "role": "North wall, two desks against"
          },
          {
            "object_id": "wall_s_c",
            "role": "South wall, window, and reading chair"
          },
          {
            "object_id": "wall_w_c",
            "role": "West wall, tea corner"
          },
          {
            "object_id": "wall_e_c",
            "role": "East wall, double bookshelves"
          },
          {
            "object_id": "ceiling_c",
            "role": "Ceiling, enclosed indoor volume"
          },
          {
            "object_id": "window_s_c",
            "role": "South window, providing lighting and scale cues"
          },
          {
            "object_id": "desk_c1",
            "role": "Desk 1, west side of the north wall, equipped with a monitor"
          },
          {
            "object_id": "desk_c2",
            "role": "Office Desk 2, east side of the north wall, equipped with a mug and book set, 30 cm from c1"
          },
          {
            "object_id": "chair_c1",
            "role": "Swivel chair 1, facing desk_c1"
          },
          {
            "object_id": "chair_c2",
            "role": "Swivel chair 2, facing desk_c2"
          },
          {
            "object_id": "monitor_c",
            "role": "Monitor, on desk_c1 surface"
          },
          {
            "object_id": "mug_c1",
            "role": "Mug, on desk_c1 surface"
          },
          {
            "object_id": "mug_c2",
            "role": "Mug, on desk_c2 surface"
          },
          {
            "object_id": "bookcase_c1",
            "role": "Bookshelf 1, south side of east wall"
          },
          {
            "object_id": "bookcase_c2",
            "role": "Bookcase 2, north side of east wall, adjacent to c1"
          },
          {
            "object_id": "books_c1",
            "role": "Book group, placed vertically at the left corner of desk_c1"
          },
          {
            "object_id": "books_c2",
            "role": "Book group, standing vertically at the left corner of Desk 2"
          },
          {
            "object_id": "sidecab_c",
            "role": "Filing cabinet on the west wall, with only one storage box on top, used for daily storage purposes."
          },
          {
            "object_id": "bin_c",
            "role": "Bin, sideboard countertop"
          },
          {
            "object_id": "cooler_c",
            "role": "Water dispenser, 0.8 m north of west wall side cabinet"
          },
          {
            "object_id": "lamp_c",
            "role": "Desk lamp, front-right corner of Office Desk 1 surface, reading illumination"
          },
          {
            "object_id": "plant_c",
            "role": "Potted plant by the window, located east of the reading chair, with centers 1.2 meters apart, preserving a continuous east-side passage."
          },
          {
            "object_id": "armchair_c",
            "role": "Single reading chair, under window facing into room"
          }
        ],
        "relations": [
          {
            "source": "desk_c1",
            "type": "near",
            "target": "wall_n_c",
            "description": "Against north wall, desktop workspace"
          },
          {
            "source": "desk_c2",
            "type": "near",
            "target": "wall_n_c",
            "description": "30 cm gap from the north wall and c1"
          },
          {
            "source": "chair_c1",
            "type": "facing",
            "target": "desk_c1",
            "description": "Face the desk, leave legroom"
          },
          {
            "source": "chair_c2",
            "type": "facing",
            "target": "desk_c2",
            "description": "Facing the desk; position and orientation match the declared usage function"
          },
          {
            "source": "monitor_c",
            "type": "supported_by",
            "target": "desk_c1",
            "description": "The base is supported by the left desk, the screen front faces the swivel chair at the left desk, using the calibrated native asset front to calculate orientation."
          },
          {
            "source": "mug_c1",
            "type": "supported_by",
            "target": "desk_c1",
            "description": "Dynamic component, surface settling"
          },
          {
            "source": "mug_c2",
            "type": "supported_by",
            "target": "desk_c2",
            "description": "Dynamic component, surface settling"
          },
          {
            "source": "books_c1",
            "type": "supported_by",
            "target": "desk_c1",
            "description": "Book group placed vertically at the left corner of Desk 1, supported by the desk surface"
          },
          {
            "source": "books_c2",
            "type": "supported_by",
            "target": "desk_c2",
            "description": "Book group stands vertically at the left corner of Desk 2 surface, supported by the desk, forming a same-model dual-desk distinction with the book group on Desk 1"
          },
          {
            "source": "sidecab_c",
            "type": "near",
            "target": "wall_w_c",
            "description": "The filing cabinet serves as daily storage against the west wall, with storage boxes on top, and is not used as a food preparation counter."
          },
          {
            "source": "bin_c",
            "type": "supported_by",
            "target": "sidecab_c",
            "description": "Placed on the countertop, position and orientation consistent with declared usage function"
          },
          {
            "source": "cooler_c",
            "type": "near",
            "target": "sidecab_c",
            "description": "Water point against the wall, approx. 0.9m north of the file cabinet."
          },
          {
            "source": "armchair_c",
            "type": "near",
            "target": "window_s_c",
            "description": "Reading position under the window, back facing the south window, front facing the room, leaving approx. 0.3 m installation clearance behind, with passage on the side."
          },
          {
            "source": "lamp_c",
            "type": "supported_by",
            "target": "desk_c1",
            "description": "The desk lamp base rests on the front-right corner of Desk 1's surface, offset from the monitor and book group on the left corner, providing effective desk lighting"
          },
          {
            "source": "plant_c",
            "type": "supported_by",
            "target": "floor_c",
            "description": "Window-side floor, defining soft zones"
          },
          {
            "source": "window_s_c",
            "type": "mounted_to",
            "target": "wall_s_c",
            "description": "Embedded in the south wall, position and orientation consistent with declared usage function"
          }
        ],
        "physical_assumptions": [
          "Desk/chair/cabinet/window are static (native USD collision bodies); two desks and two chairs are the same model but distinguishable by persistent world coordinates and IDs.",
          "Mug 0.35 kg, single book 0.4 kg, book set 2.0 kg, storage box 0.5 kg; static friction 0.45 and kinetic friction 0.38 are synthetic priors; contact and settling are based on this native collection receipt, with no claim of real-world measurement.",
          "The desk lamp is a static object in the front-right area of the left desk, supported by the surface of Desk 1; tipping is not tested.",
          "Window asset transparency adjusted via native_opacity_multiplier prior, not claiming optically measured transmittance"
        ]
      }
    ],
    "reuse_constraints": "Prohibit reuse of any historical scenes outside selected_scenes, their collection directories, and derived datasets (including policy.json deletion lists and old artifacts such as operations/fr-eval100); historical artifacts may only serve as interface format references and must not enter this GT, media, or statistics. After new scene acceptance, register in scene-library/catalog.json (recording task_id, revision, program path, acceptance receipt).",
    "preview_policy": "Each SceneProgram first undergoes `spatialforge_preview` to check support chains and bounding box conflicts; after fixes, proceed to `spatialforge_capture` for collection; after collection, inspect real images and native receipts one by one; both `scene_admission.json` and `scene_acceptance.json` must pass to enter S3; maximum two automatic fixes, if still failing, stop at this stage and report gaps truthfully."
  },
  "annotations": {
    "authority_source": "Three layers of authority: (1) Official asset measurements—Isaac asset library USD geometric bounds (metric bounding boxes registered in native_assets); (2) SceneProgram authored parameters—precise dimensions and poses of walls/floors/markers and custom composites; (3) Isaac simulation capture receipts—settled_center, world_transform, and camera calibration matrices for each entity in capture/evidence.json. Model predictions (SAM3/DA3/FLUX, etc.) do not enter the annotation pipeline; this dataset does not use any model output as Ground Truth.",
    "fields": "One annotation record per entity: scene_id, object_id, label (public name), kind, dynamic, size_xyz_m (official/authored dimensions), authored_center_m and settled_center_m (world coordinate system, Z-up, meters), yaw_deg, longest_local_extent_cm, world_aabb, top_z_m, support_chain, collision receipt summary; one record per camera position: camera_id, image path, resolution, focal_length_mm, aperture_mm, view matrix (raw value from collection receipt), projection intrinsic matrix K; one item per question: item_id, template_id, task_id, protocol_id, parameters, media hash, answer, tolerance_config, seed, split, scene_group_id, provenance (program and receipt paths), question_spec.",
    "derivation": "Center distance = L2(settled_center_A, settled_center_B); minimum surface distance = 3D gap of authored AABBs max(0, combined per-axis gap) (horizontal gap for lateral pairs on the same support surface); contact pairs and penetration pairs are directly excluded; camera distance = norm of settled_center in camera coordinates solved via K⁻¹ back-projection and camera-world transformation | Euclidean distance to center | and z-component (corresponding to C03/C05 respectively); longest edge = official max(size_xyz) converted to centimeters (authored local bounding box for composite parts); count = cardinality of the full set of entity IDs based on predicates. All numerical values are first derived by the generation script using frozen formulas and cross-checked with evidence.json; objects with deviations >2cm use the receipt's settled_center as the reference, with differences recorded. C01-T02 uses native triangular mesh nearest surface points and 3D distance, with contact set to zero and penetrations excluded; non-laterally dominant entity pairs are excluded as originally planned, without adding an extra threshold requiring nearest points to be at the same height. Public nearest point markers are consistent with the same-source real K/depth; AABB gaps cannot replace ground truth.",
    "alignment": "Public media = Programmatic projection annotations overlaid on real captured PNGs: Object green boxes are convex hulls of projected AABB octants from evidence; ID text labels are placed above boxes. Marker point P for C01-T03 is drawn as a cross + label via programmatic projection. Coordinate origin/pixel system and view matrix are from the same source and frame. Verify consistency per question between 'question object name - media annotation - parameters binding'. Use only registered asset labels for object names (e.g., 'Office Desk', 'Bookshelf'); do not invent names.",
    "validation": "Automated validation: GT recalculation consistent (comparison of two independent implementations), media files exist and are PNG, answer does not appear in stem/context/options text for any item, C04 adjacent rank difference >0.12m, C05 |Δz| falls within annotated labels, C11 boundary distance and radius difference >0.15m. Manual spot check: At least 1 item per template verified by humans against real captures for answerability, results recorded in qc/spot_check.md."
  },
  "questions": {
    "public_observations": "Public materials = 2–4 real captured views of the same scene (including panoramas and relevant close-ups). Objects are marked with color boxes + persistent IDs. Question conditions declare: metric units, coordinate system definitions for distance/depth, marker points for C01-T03 shown in images, counting predicates and boundary rules for C11, and identical judgment tolerances for C05. Absolute distance questions require at least two views with different baselines or one view with known-size furniture and ground calibration (satisfying 'calibrated multi-view/recoverable scale' admission). Do not publish camera pose values or any coordinate tables.",
    "answerability": "Answerability for each question relies on a closed loop of three elements: (1) the target object has a clear bounding box and ID in public media; (2) scale is recovered via multi-parallax or known furniture dimension cues (for the protocol-permitted computational version, camera calibration is recorded as provided_information); (3) all judgment rules are written into the question conditions. During generation, verify that the target's projection in both views is not completely occluded for each question.",
    "output_contract": "Numerical question: {\"value\": number, \"unit\": \"m|cm\"}; Multiple-choice/label questions: candidate ID or label string; sorting questions: ID array; grouping questions not applicable (C04-T03 not selected); integer questions: non-negative integers. Missing answers/format errors retain the original answer, score 0, and are listed separately.",
    "difficulty_design": "Distance span 0.3–4.5 m, sizes 18–222 cm, C09 intentionally includes 'near small object vs. far large object' reversal pairs, C04 ranking includes 0.12–0.35 m rank intervals, C11 radius tiers include both dense and sparse distributions around anchors. Ten questions per template are distributed across 4(train)/3(dev)/3(test) scenes to avoid concentration within a single scene for a given template.",
    "anti_shortcut_checks": "Checklist: Candidate order randomization (correct answer position uniform); 'larger/closer' label balance in both directions; proportion of pixel area vs. real size conflict pairs ≥40% (C09); center distance and surface distance answers from different sources (preventing mutual leakage); question text and media filenames do not contain numeric answers or coordinates; when C01-T01 and C04 reuse pairs within the same scene, answers are independently derived; prohibited from using hidden GT fields (camera pose tables, coordinates) as public conditions.",
    "example": "Example (no ground truth, fields follow question_spec structure): stem='Observe Figure 1 and Figure 2 (two camera views of the same office, with green boxes and IDs marking objects). Estimate the straight-line distance between the geometric centers of the "Office Desk" (03) and the "Bookshelf" (11) in meters.' context='The two images are from different positions of the same calibrated camera; IDs in the images only identify object identity.' conditions='The answer is the 3D Euclidean distance from center to center, in meters, rounded to one decimal place; do not convert from pixel distance.' options=[] response='Submit a numerical value with the unit m.' media_labels='Figure 1: Panoramic office view (with object ID boxes)', 'Figure 2: Side view (with object ID boxes)'; parameter_bindings are identical to the source parameters."
  },
  "dataset": {
    "target_items": 100,
    "split_policy": "Fixed partitioning by native scene: Office workspace train, 4 questions per template, total 40; Living/reception corner dev, 3 questions per template, total 30; Reading/tea corner test, 3 questions per template, total 30. 10 questions per template across 10 templates, total 100, seed=20261105. Same scene and its derived questions always remain in the original partition; do not rewrite source records or change assigned scene group partitions. Explicitly enable preserve_source_splits=true; input split=train serves only as the default partition for programmatic questions without records. Mixed evaluation reports list actual question counts per partition; SFT includes only train questions, mixed data does not output training_bundle. Sealed mode is not enabled this round. Historical estimates of ~34/33/33 from original scene hard requirements are retained; actual question distribution 40/30/30 and discrepancies are explained in the report.",
    "seed": 20261105,
    "grouping": "scene_group_id=scene-v1:<scene_id>; question pairs (same object pair across different templates) share underlying geometry but partitioning is determined by scene; balanced sampling of 4/3/3 per scene within each template.",
    "deduplication": "The combination of (template_id, object set) is unique across the entire dataset; center distance and surface spacing are allowed to coexist for the same object pair (different measurement definitions); rewritten questions are not generated (template is the protocol, no natural variants masquerading as new questions).",
    "balance": "Template 10×10 strictly evenly divided (remainder 0); scene×template distribution 4/3/3; numerical answer span quantile alignment (distance 0.3–4.5m uniformly bucketed); correct option positions for multiple-choice questions uniformly distributed; C09 reversal pairs ≥4 questions. Gaps recorded truthfully: if a template cannot reach 10 questions due to exclusion rules, report actual production and reasons, do not reallocate quotas across templates."
  },
  "scoring": {
    "metrics": [
      {
        "template_id": "C01-T01",
        "metric": "MAE + Accuracy within tolerance",
        "unit": "m",
        "tolerance": "tau=max(0.02, 0.05*|gt|); for near-zero values (|gt|<0.1m), consider only absolute error",
        "aggregation": "Mean within template; overview does not average physical quantities across templates"
      },
      {
        "template_id": "C01-T02",
        "metric": "MAE + Accuracy within tolerance",
        "unit": "m",
        "tolerance": "tau=max(0.02, 0.05*|gt|), contact zero-value samples use absolute error.",
        "aggregation": "Template Mean"
      },
      {
        "template_id": "C01-T03",
        "metric": "MAE + Accuracy within tolerance",
        "unit": "m",
        "tolerance": "tau=max(0.02, 0.05*|gt|)",
        "aggregation": "Template Mean"
      },
      {
        "template_id": "C03-T01",
        "metric": "MAE + accuracy within tolerance (defined by Euclidean distance of centers)",
        "unit": "m",
        "tolerance": "tau=max(0.02, 0.05*|gt|)",
        "aggregation": "Mean within template; off-axis angles bucketed separately"
      },
      {
        "template_id": "C04-T01",
        "metric": "Nearest object accuracy",
        "unit": "%",
        "tolerance": "Unique nearest neighbor with >0.15m gap to second place (not disclosed in question)",
        "aggregation": "Accuracy; confusion report on the distance rank of incorrectly selected objects"
      },
      {
        "template_id": "C04-T02",
        "metric": "Full ranking accuracy + average Kendall tau-b",
        "unit": "Ratio",
        "tolerance": "Strict total order; missing or duplicate items result in a score of 0 for the question",
        "aggregation": "Mean of two metrics separately"
      },
      {
        "template_id": "C05-T01",
        "metric": "Three-class accuracy (smaller/larger/same)",
        "unit": "%",
        "tolerance": "Labels are determined as identical if |Δz|≤0.1m (the question condition discloses this rule)",
        "aggregation": "Accuracy; 'Identical' category reported separately"
      },
      {
        "template_id": "C07-T02",
        "metric": "MAE + Accuracy within tolerance",
        "unit": "cm",
        "tolerance": "tau=max(1cm, 0.05*|gt|)",
        "aggregation": "Mean within template, bucketed by size"
      },
      {
        "template_id": "C09-T01",
        "metric": "Comparison Accuracy",
        "unit": "%",
        "tolerance": "Difference in longest edge of two objects ≥8% (guaranteed during generation)",
        "aggregation": "Overall + 'Pixel/Real Inversion' slice"
      },
      {
        "template_id": "C11-T01",
        "metric": "Integer precision + count error distribution",
        "unit": "Item",
        "tolerance": "Exact Match",
        "aggregation": "Accuracy within template, error histogram"
      }
    ],
    "missing_response": "Missing/Refusal/Format Error: Retain the original output, score the question as 0, and list error types separately in a diagnostic table outside the capability mean.",
    "baselines": "Design three baselines (no model evaluation in this run; only deliver the scorer and baseline definitions with the dataset): Random baseline (multiple-choice by candidate count, numerical by uniform sampling within GT±tau, ranking by random permutation), Center Prior baseline (always answer the median distance to the scene center), and Depth Image Pixel baseline (estimate distance from monocular image pixel size to validate anti-shortcut design).",
    "model_evaluation": "This session only produces datasets and quality checks; do not call any unauthorized target model evaluation interfaces; scoring is executed by the delivered verifier during evaluation."
  },
  "quality_gates": [
    {
      "id": "QG-ADMISSION",
      "check": "captures/<scene>/scene_admission.json exists for each scene and passes enforcement (program submission precedes capture, policy source bound to this plan path)",
      "threshold": "admission has no errors; provenance.sources points to this save plan",
      "evidence": "captures/<scene>/scene_admission.json + formal plan path and version binding",
      "on_failure": "Correct the program based on specific admission issues, then re-preview and capture. For repeated execution failures, fix the execution layer first, preserve existing files, and do not request approval repeatedly for fixed counts."
    },
    {
      "id": "QG-ACCEPTANCE",
      "check": "scene_acceptance.json passed=true and includes per-image life review (object identity/scale/support/functional layout/circulation clearance/material lighting, six items, each referencing real views) and native collision settling receipts.",
      "threshold": "passed=true, no unresolved high-severity issues; each revision addresses specific defects, retaining new actual collection and acceptance receipts.",
      "evidence": "captures/<scene>/scene_acceptance.json, review trace, view_*.png real captures",
      "on_failure": "Read actual issues, pinpoint-fix the program, and recapture; verify support, functional orientation, living usage, and passage; handle visual misjudgments in conjunction with relevant camera positions and execution evidence, preserve real defects, and do not substitute old pass records for new acceptance."
    },
    {
      "id": "QG-GT-PROVENANCE",
      "check": "The answer for each item can be independently recomputed and verified consistent by the program from evidence.json/authored geometry; model prediction fields must not appear in annotation records.",
      "threshold": "Recomputation consistency rate 100%; dual-implementation deviation ≤1e-6",
      "evidence": "annotations/ recomputation logs + items source JSON",
      "on_failure": "Exclude this question and record gap; re-derive after oracle fix"
    },
    {
      "id": "QG-COVERAGE",
      "check": "Actual question volume: Template×10, Scenarios×(34,33,33), no cross-region splits for the same scenario",
      "threshold": "Target 100; gaps require per-template reason listing",
      "evidence": "dataset/report exact count per template + qc/coverage.csv",
      "on_failure": "If exclusion causes gaps: Report actual production honestly (do not pad across templates), and specify quantity and reason in the S5 report."
    },
    {
      "id": "QG-NOLEAK",
      "check": "Answer values/coordinates/internal IDs do not appear in stem, context, conditions, option text, or media filenames; 'same/equidistant' labels contain no hints beyond hidden thresholds",
      "threshold": "Auto-scan hits: 0; manual spot-check of 10 questions: 0 leaks",
      "evidence": "qc/leak_scan.json + qc/spot_check.md",
      "on_failure": "Rewrite question wording and recheck; do not export if failed"
    },
    {
      "id": "QG-MEDIA",
      "check": "PNG referenced in each question exists, is decodable, resolution ≥800×600, and overlay markers align with original capture canvas (projection boxes fall on objects)",
      "threshold": "100% valid; alignment spot-check error ≤8px",
      "evidence": "qc/media_check.json + annotated images for representative questions per template",
      "on_failure": "Re-render the media or exclude the question."
    },
    {
      "id": "QG-ANSWERABILITY",
      "check": "At least 1 question per template manually verified against public real photos to ensure answerable solely from public info (no hidden GT as condition)",
      "threshold": "10/10 templates passed",
      "evidence": "qc/spot_check.md (cite real media paths per template)",
      "on_failure": "All questions in this template require redesigned information design; model APIs do not replace manual image review"
    },
    {
      "id": "QG-SPLIT",
      "check": "scene_group_id corresponds one-to-one with split; derived files contain no cross-region copies",
      "threshold": "Violations: 0",
      "evidence": "qc/split_check.json",
      "on_failure": "Force group move or removal"
    }
  ],
  "execution": [
    {
      "stage": "S1",
      "action": "Read scene selection and the 267 template contract, decompose the 10 template × 10 question allocation and three-scene design, write this evaluation document, save the plan, bind the scene_selection input, open the review window, and wait for 5 minutes.",
      "inputs": "scene-library/selections/session-13742859....json, pipeline_catalog templates and protocols, scene-library/policy.json",
      "outputs": "Saved pipeline plan (operations/<...>/plan.json path receipt) + this assessment",
      "completion_condition": "Plan persisted and stage_review S1 approved or expired without new instructions; do not claim any collection/question count completion at this stage"
    },
    {
      "stage": "S2",
      "action": "Write and register SceneProgram based on complete summaries of the three scenes, using calibrated native assets to positively compute functional orientation; validate real assets, support, and collisions in preview, then submit Isaac native capture, conduct per-image lifestyle review combined with native receipts. If failed, perform targeted revisions for specific defects and re-capture; continue repairs under existing authorization without repeated requests for fixed counts, and avoid re-capturing without substantive changes. Open a single five-minute user window only after actual acceptance of the three scenes is complete.",
      "inputs": "S1 Plan's scenes.designs and scene_brief; saved plan path for provenance binding",
      "outputs": "captures/<scene>/ real photos view_*.png, evidence.json, scene_admission.json, scene_acceptance.json, USD export; scene library registration record",
      "completion_condition": "3 scenes with scene_acceptance.passed=true and evidence paths persisted; record gaps truthfully for failed scenes, redistribute item quotas to passed scenes (no cross-template reallocation)"
    },
    {
      "stage": "S3",
      "action": "Extract entity settled_center/world_transform/camera calibration and official dimensions from capture receipts; generate annotations table (objects+cameras+geometry); recompute GT with dual implementation; render public annotation media with numbered boxes and point markers",
      "inputs": "captures/<scene>/evidence.json, SceneProgram, native_assets size registry",
      "outputs": "annotations/ (objects/cameras/geometry jsonl), annotations/recompute_log.json, public media annotation PNG directory",
      "completion_condition": "Each acceptance scenario requires full annotation of ≥12 objects, 100% recomputation consistency, and passing media alignment spot checks"
    },
    {
      "stage": "S4",
      "action": "Generate items source JSON per question according to template protocol (including answer/admission/parameters), write evidence JSONL (all question_spec fields + parameter_bindings consistent with parameters), execute pipeline plan questions step (templates.produce protocol binding) and package step.",
      "inputs": "S3 Annotations and Media, 10 Template Contracts, Dataset Allocation Table, seed=20261105",
      "outputs": "items/ source JSON×100, evidence/evidence.jsonl, questions.csv, pipeline run dataset and package receipts",
      "completion_condition": "templates.produce and data.package step statuses completed, per-template counts persisted; gaps reported truthfully"
    },
    {
      "stage": "S5",
      "action": "Execute all QG-* quality gates (scripts + manual review of representative items per template), generate coverage/leakage/partition/media check reports and final delivery report, open S5 review window",
      "inputs": "Package artifacts, QC check scripts, spot-check list",
      "outputs": "qc/*.json|md, report.md Final delivery report (including actual production statistics, gaps, and acceptance evidence paths)",
      "completion_condition": "QG-GT-PROVENANCE/QG-NOLEAK/QG-MEDIA/QG-SPLIT all green; QG-COVERAGE reports actual production vs 100; delivery statement based solely on persisted evidence"
    }
  ],
  "delivery": {
    "artifacts": [
      {
        "stage": "S1",
        "path": "bench-office100/plan/sections/ (this assessment section JSON) + pipeline_plan returned plan path",
        "format": "json",
        "contents": "Complete evaluation document, template assignment, scene brief"
      },
      {
        "stage": "S2",
        "path": "bench-office100/captures/<scene>/view_*.png + scene_acceptance.json",
        "format": "png+json",
        "contents": "Real captured images, native physics receipts, six-item per-image living review conclusions; review window directly displays real-shot images"
      },
      {
        "stage": "S3",
        "path": "bench-office100/annotations/objects.jsonl + cameras.jsonl + recompute_log.json",
        "format": "jsonl+json",
        "contents": "Full-object geometric annotation, camera calibration, and consistent records from dual-implementation GT recalculation"
      },
      {
        "stage": "S4",
        "path": "bench-office100/questions.csv + evidence/evidence.jsonl + items/sources/*.json",
        "format": "csv+jsonl",
        "contents": "100-item question ledger (template/scene/split/output contract; answer column exists only in authority-side files, not in the public CSV), protocol binding evidence, and per-question source records."
      },
      {
        "stage": "S5",
        "path": "bench-office100/package/(public+authority)+ bench-office100/report.md + qc/",
        "format": "Directory + md + json",
        "contents": "Public question pack (media + prompts + answer interface), private authority (GT/tolerance/hash), quality gate report, final delivery report"
      }
    ],
    "acceptance": "Acceptance entry point = stage_review: Display artifacts from the five windows one by one + QG results table in report.md. Declare delivery only if acceptance passes for all 3 scenarios, GT recalculation is 100%, and leak/media/partition scans show 0 violations. Report actual item count (target 100). List any failed items as gaps rather than silently degrading."
  },
  "risks": [
    {
      "issue": "Isaac desktop queue congestion or worker exit causing collection timeout/interruption",
      "impact": "S2 delay, question delivery postponed",
      "mitigation": "Capture retention jobs resume with the same request_key; execution failures do not consume the design revision budget; complete S3 generator and QC scripts during the waiting period",
      "status": "Pending Observation"
    },
    {
      "issue": "Real asset library is office category (no bed/kitchen), indoor diversity limited",
      "impact": "Scene semantic distribution leans towards office/living; indoor coverage excludes bathrooms and kitchens",
      "mitigation": "Maximize layout differences using three functional roles; declare coverage boundaries in the report; do not introduce unregistered external asset paths.",
      "status": "Accepted, written into coverage scope declaration"
    },
    {
      "issue": "Surface minimum spacing (C01-T02) using AABB analytical solutions has conservative bias for non-convex furniture (chair legs, lamp shades).",
      "impact": "Individual question GT overestimates gaps",
      "mitigation": "Resolve object pairs for this question using only convex hulls, or switch to collision-body convex hull spacing; exclude indeterminate questions and log gaps without lowering standards.",
      "status": "Pairwise verification during generation"
    },
    {
      "issue": "A template has fewer than 10 questions after filtering (penetration/equidistance/occlusion)",
      "impact": "Actual production <100",
      "mitigation": "Redundant design for object pair candidate pool (≥18 candidate pairs per template); if still insufficient, honestly report actual production and reasons",
      "status": "Quota protection design, pending validation"
    },
    {
      "issue": "Per-image life review model network timeout",
      "impact": "Acceptance process stall",
      "mitigation": "Use spatialforge_retry only for transmission failures during the review phase to retry the same frozen capture, ≤2 times, without consuming design revisions; quality failures require program fixes and recapture",
      "status": "Plan ready"
    },
    {
      "issue": "Planned thresholds (tau, 0.12m rank interval, etc.) have not been frozen via empirical calibration.",
      "impact": "Scoring tolerance may be loose/tight",
      "mitigation": "Upon delivery, explicitly publish tolerance_config with the package and mark it as an initial design value in the report; freeze before formal evaluation.",
      "status": "pending confirmation"
    }
  ]
}
```

This scene revision: Fixed ineffective guest area fill-light code and potted plant spatial overlap, added homologous calibration views. Retained three scenes, ten questions per template across ten templates, scoring contract, and the concluded S1 user window; preparation files must not be treated as accepted deliverables.
