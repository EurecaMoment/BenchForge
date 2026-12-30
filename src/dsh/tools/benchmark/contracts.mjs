export const definitions = {
  "isaac_sim": "Native Isaac Sim operations. To render new viewpoints of this conversation's previously captured and retained scene, use action=capture_views with request={task_id, revision, cameras:[{id, position:[x,y,z], target:[x,y,z]}]}. Returns native job IDs immediately when frames are pending. Continue other work and use the returned resume arguments to collect the same jobs and publish one calibrated RGB and annotation ZIP per camera. For a new SceneProgram capture use benchforge_capture with scene_program_path. For trajectory deficits prefer completion.dispatch_batch or invoke benchforge.prepare_trajectory_batch with compatible routes. Use validate_only=true on a batch of drafts for preflight. Use launch_independent when several plans reference one import. Resume by the returned batch handle and collect_all. Discover native operations with action=guide. Submit or invoke once with a stable request_id and unchanged payload, wait on the job and download manifest artifacts. Before annotating a recorded camera trajectory or building S3 candidates, use register_trajectory on its existing native jobs and use the returned episode.id as provenance.native_episode_id.",
  "catalog": "Discover callable production tools and exact request examples. See exact request examples and the V2 task template catalog.",
  "status": "Read persisted operation results and artifact paths. Does not retry operations.",
  "plan": "Save a benchmark brief. Planning and capability choices belong to you; no fixed stage sequence.",
  "model_infer": "Call the configured OpenAI-compatible vision model for semantic annotation suggestions. Responses are predictions that can guide annotation or repair; source labels remain authoritative.",
  "habitat": "Capture real Habitat RGB, depth and agent state with the bundled collector in its configured environment.",
  "libero": "Collect LIBERO observations and simulator state using demo or zero actions in its configured environment.",
  "carla": "Capture CARLA views and actor metadata from a configured running server.",
  "evidence": "Import evidence JSONL. provenance.path references one JSON source document; selectors are JSON pointers into it. All relative paths resolve against the input JSONL directory. media contains public images only; assets retains private raw depth, labels and oracle code. Derive JSON oracle outputs from binary simulation inputs in task code.",
  "build": "Build model-visible items/media plus separate authority sources and private assets, deriving answers from source JSON and reporting coverage. Keep raw depth and authority labels in the evidence side of the bundle.",
  "evaluate": "Score saved predictions with exact match; report missing answers. Does not call model APIs.",
  "pipeline_catalog": "Resolve candidate capabilities to exact admitted template versions, conditions and execution support. Section template_inventory searches all templates in one library and shows binding status. Read section=plan_template for the assessment schema. Read contracts_in for the shared execution and question-authoring contracts, or request include_contracts=true to receive them inline.",
  "pipeline_plan": "Save a durable S1 request with request_path, or use assessment_path with matching selections and inputs. Use saved requirements, exact template and source records, and declared defaults. Register executable composed candidates in inputs.template_candidates and complete independent admission from accepted samples before S4. Record unresolved values instead of guessing IDs, evidence or hard requirements. Validate the current draft with validate_only=true, apply the returned issues together in place and submit the same file with false. Omitted production inputs and equivalent allocations inherit from the active plan. For a user edit, read edit_revision.base_plan and user_markdown and follow applies_edit and markdown_resolution. While S2–S5 is unfinished, needs_execution_repair returns resume arguments for the active run. Repair its inputs and preserve its review. A material contract change follows review_revision; independent production requires a separate authorized request.",
  "pipeline_run": "Execute or resume the frozen S1–S5 plan. Omit run for the stable managed run, or supply it for an intentionally separate run. Use existing receipts and returned resume arguments. For a task with task_id, pass bindings.recovery={state_rev,task_id,value} from decision.recovery_work. Batch distinct targets of the same binding as an array. S3 value is an incremental array unless completion.submission is complete_ledger, which requires one complete JSONL path as a string, S4 a JSONL path, item repairs a map of affected IDs. Omit value for automatic replay. After S2 review, bind collected, annotated evidence to S3 collection.validate. Use bindings.evidence_by_step={collection_step:[new JSONL paths]} for an incremental batch including s3_collection.evidence. For camera pairs the array can include {task_id,revision,native_episode_ids:[...]} from registered tracks. One string is a replacement ledger. Use bindings.question_evidence_by_step={question_step: JSONL path} for S4. Completed steps keep their accepted ledger. To screen and cap a new candidate pool, use bindings.candidate_evidence_by_step. Use bindings.candidate_fallback_by_step after the primary path stops without certified gains. Read pipeline_status for the current stage and artifact paths.",
  "pipeline_status": "Read the persisted pipeline step states and artifacts without submitting or retrying work.",
  "pipeline_artifacts": "Inspect the typed artifact lineage for a persisted run. This is a read-only manifest of candidates, contracts and parent references; it does not approve a benchmark or retry a step.",
  "pipeline_repair_plan": "Create a deterministic, reviewable repair proposal for one failed artifact. It selects the smallest repair scope from the failure code and never changes GT, templates or remote services.",
  "pipeline_evaluate": "Score saved answers with the template program. For a closed-loop item, use interaction_item and the action prefix to get the current observation and completion status.",
  "adapt_capture": "Convert native Habitat/LIBERO/CARLA capture to compiler evidence. Habitat samples continuous visible surface regions and computes calibrated camera range from raw depth; semantic labels come from the selected source records.",
  "stage_review": "Observe the single durable review for a stage. The backend checks the artifact using the saved continuation_mode. Automatic mode releases a passed check immediately. Manual mode waits for user continuation. Legacy timed mode performs the configured checks and waits. Open only with the saved plan or current runner receipt. Use the existing review_id. When check_failed, fix the reported issue and retry; when needs_input, apply the user instruction before acknowledge. The workbench owns user pause and early continue. Dependent production requires can_continue.",
  "acquire": "Import local records or download an explicitly selected dataset file, preserving original labels and source fields.",
  "normalize": "Normalize JSONL/JSON/CSV/Parquet/images into reusable evidence records; preserve original source fields.",
  "clean": "Clean selected records and readable media; optional Data-Juicer cleans derived text without overwriting labels.",
  "literature": "Retrieve primary papers from explicit URLs or an arXiv query and extract full text. Downloaded papers remain unread until inspected.",
  "research_review": "Bind literature claims to exact passages in downloaded text; reject fabricated or absent quotations.",
  "design": "Validate benchmark intent, capability definitions, source/template/metric bindings and emit Q-matrix plus specification.",
  "score": "Score saved predictions with declared deterministic metrics and stratified reports; missing score zero, duplicate/unknown IDs fail.",
  "model_eval": "Run configured models on registered public observations and save real outcome receipts. An audited development run produces calibration and next-production feedback. Use a bounded calibration sample for an authorized pilot.",
  "baselines": "Run first-choice and seeded random-choice controls without reading gold in the responder. Results are proxy diagnostics.",
  "package": "Create public and authority packages with media and questions. Optionally include a caller-provided reproducibility bundle.",
  "report": "Merge real/proxy score files into a model-item matrix and evaluation report, rejecting duplicate responses.",
  "usage": "Summarize exact provider usage counters from an explicit DSH event export; disclose absent counters and subtree coverage."
};

export const schemas = {
  "isaac_sim": {
    "action":{"type":"string","enum":["guide","capabilities","catalog","assets","upload","submit","invoke","status","wait","cancel","download","capture_views","open_scene","collect_trajectories","collect_trajectory_batch","sync_jobs","register_trajectories","register_trajectory"],"required":true},
    "operation":{"type":"string","description":"For guide only: exact live capability name, such as extension.asset.import, to read its full schema and scope."},
    "feature_id":{"type":"string","description":"Catalog feature ID for guide/catalog filtering or invoke. This is not an extension operation name."},
    "request":{"type":"object","additionalProperties":true,"description":"open_scene takes {task_id,revision} for a formally accepted scene in this conversation. collect_trajectories advances a checkpointed multi-camera plan; submit with {plan_path} and resume with the same request_id alone. For distinct imported worlds, use collect_trajectory_batch with {routes:[{request_id,plan_path}]} (up to eight). The Host resumes each pending route independently. register_trajectories accepts {requests:[...]} or {requests_path} for original completed job tuples sharing one import. sync_jobs takes {job_ids} and returns compact native states. register_trajectory takes {task_id,revision,import_job_id,samples:[{camera_edit,physics_step,state_observation,sensor_capture}, ...]}. Supply 2–64 ordered samples with distinct original step, observation and capture jobs. Use the template minimum (normally at least 3 for trajectory evidence). Set camera_path once at request level for batched or inherited cameras. Omit camera_edit while inheriting a fixed pose. Only set body_path for a measured rigid body. capture_views requires source task_id, revision and 1–32 cameras. Each has position, target and optional id, focal_length_mm, horizontal_aperture_mm. Optional render_mode uses the configured renderer by default. Optional size and spp default to the published source quality. Optional channels declares required channels from rgb, depth_m, range_m, normal_world, instance_id, semantic_id and valid. Every ZIP carries the full verified native bundle. A pending response includes resume arguments that preserve the original batch identity. For upload of an unchanged capture/scene.usdz containing native MDL, pass its task_id and revision here. For submit, provide the native task object. For invoke, provide feature arguments."},
    "request_id":{"type":"string","description":"Stable identity for this exact native submission. Omit to use the DSH session/tool-call identity."},
    "compact":{"type":"boolean","description":"Return native job status and keep full receipts on the Host."},
    "job_id":{"type":"string"},
    "operation_id":{"type":"string","description":"For status of a completed capture_views job: optional capture operation_id for direct lookup of older receipts."},
    "source_path":{"type":"string","description":"Existing upload source file in this conversation workspace."},
    "asset_id":{"type":"string","description":"Omit on the first upload. For additional bundle files, use an asset_id returned by upload or assets in this conversation."},
    "relative_path":{"type":"string"},
    "timeout_seconds":{"type":"number","description":"Bounded observation wait, up to 60 seconds."}
  },
  "stage_review": {
    "action": {
      "type": "string",
      "enum": [
        "open",
        "status",
        "wait",
        "continue",
        "pause",
        "instruction",
        "acknowledge",
        "retry"
      ]
    },
    "stage": {
      "type": "string",
      "enum": [
        "S1",
        "S2",
        "S3",
        "S4",
        "S5"
      ]
    },
    "key": {
      "type": "string"
    },
    "artifact": {
      "type": "string"
    },
    "review_id": {
      "type": "integer"
    },
    "instruction": {
      "type": "string"
    },
    "timeout_seconds": {
      "type": "number",
      "default": 60,
      "description": "Single observation call budget, 0..300 seconds; default 60. Follow the configured continuation_mode and backend can_continue result; this call budget does not set a user-wait duration or grant approval."
    }
  },
  "pipeline_catalog": {
    "executable_only": {"type":"boolean","description":"Return only templates with runnable bindings. Combine with task_ids to find runnable alternatives."},
    "include_generation_profiles": {"type":"boolean","description":"In template_inventory, include generation configurations inside each matching canonical template."},
    "include_contracts": {"type":"boolean","description":"Include full shared execution and question-authoring contracts inline; otherwise read contracts_in."},
    "section": {
      "type": "string",
      "enum": [
        "pipelines",
        "capabilities",
        "tasks",
        "templates",
        "template_inventory",
        "protocol",
        "plan_template"
      ]
    },
    "capability": {
      "type": "string"
    },
    "template_ids": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "task_ids": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "query": {
      "type": "string"
    },
    "item_id": {
      "type": "string"
    },
    "offset": {
      "type": "integer",
      "description": "Nonnegative offset; default 0"
    },
    "limit": {
      "type": "integer",
      "description": "Positive page size; default 12"
    }
  },
  "pipeline_plan": {
    "measurement_feedback_id": {
      "type": "string",
      "description": "Optional completed development model_eval operation ID from this conversation. A new production round automatically reuses compatible development diagnostics when available. Review the suggested variants and preserve user constraints."
    },
    "request_path": {
      "type": "string",
      "description": "JSON request file relative to workspace or absolute. Preferred for large plans and edits: save once, submit its path. File cannot be combined with inline plan fields. validate_only may be stored in the file; an explicit tool argument overrides it. Host session context is preserved."
    },
    "assessment_path": {
      "type": "string",
      "description": "Saved assessment JSON file relative to workspace or absolute. Use with matching selections/inputs instead of copying its contents into assessment; cannot combine with assessment."
    },
    "validate_only": {
      "type": "boolean",
      "description": "Check the saved plan without saving a production plan or opening S1. May be stored in request_path; an explicit tool argument takes precedence. Returns all correction issues; edit only those fields in the same file, then submit with false."
    },
    "new_task": {
      "type": "boolean",
      "default": false,
      "description": "The Host binds independent production to the current user's New production request. Reusing a request file or setting this flag cannot authorize a new round. Ordinary repairs keep the active task and S1."
    },
    "applies_edit": {
      "type": "string",
      "description": "Path of the active user-edited plan. Preserve its exact user_markdown, protected scene_selection and split. For an explicitly changed assessment-yaml block, retain its assessment, selections and inputs exactly. Otherwise resolve changed prose with one markdown_resolution entry per changed assessment leaf. Match any revised seed to assessment.dataset.seed and implement prose changes in the executable steps or evidence."
    },
    "user_markdown": {
      "type": "string",
      "description": "Exact complete user-edited Markdown from the active plan. Required unchanged when applying."
    },
    "markdown_resolution": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "properties": {
          "path": {
            "type": "string",
            "required": true,
            "description": "Assessment-relative dot path; array positions are decimal indices, e.g. coverage.0.count."
          },
          "before": {
            "oneOf": [
              {
                "type": "string"
              },
              {
                "type": "number"
              },
              {
                "type": "boolean"
              },
              {
                "type": "null"
              },
              {
                "type": "object",
                "additionalProperties": true
              },
              {
                "type": "array",
                "items": {
                  "type": "json"
                }
              }
            ],
            "description": "Exact old JSON value for this field."
          },
          "after": {
            "oneOf": [
              {
                "type": "string"
              },
              {
                "type": "number"
              },
              {
                "type": "boolean"
              },
              {
                "type": "null"
              },
              {
                "type": "object",
                "additionalProperties": true
              },
              {
                "type": "array",
                "items": {
                  "type": "json"
                }
              }
            ],
            "description": "Exact resolved new JSON value for this field."
          },
          "instruction": {
            "type": "string",
            "required": true,
            "description": "Exact quote outside the YAML block from newly added/modified prose absent from the old version, or old prose actually deleted in the new version. Unchanged or nonexistent quotes are rejected."
          }
        }
      }
    },
    "assessment": {
      "type": "object",
      "additionalProperties": true,
      "description": "Complete resolved assessment. For prose-only edits, synchronize quantity fields with selections and inputs; validate against the saved scene selection."
    },
    "objective": {
      "type": "string"
    },
    "pipeline_id": {
      "type": "string"
    },
    "capability": {
      "type": "string"
    },
    "capabilities": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "template_ids": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "task_ids": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "target_items": {
      "type": "integer"
    },
    "selections": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": false,
        "properties": {
          "template_ids": {
            "type": "array",
            "items": {
              "type": "string"
            },
            "required": true
          },
          "count": {
            "type": "integer",
            "required": true
          },
          "reason": {
            "type": "string",
            "required": true
          },
          "instance_quota": {
            "type": "object",
            "additionalProperties": false,
            "properties": {
              "layouts": {"type": "integer", "required": true},
              "instances": {"type": "integer", "required": true},
              "max_items_per_instance": {"type": "integer", "required": true},
              "conditions": {"type": "object", "additionalProperties": false, "properties": {
                "multi_view": {"type": "integer"},
                "native_motion": {"type": "integer"},
                "interactive": {"type": "integer"}
              }}
            }
          },
          "difficulty_band": {
            "type": "string",
            "enum": ["Basic", "Intermediate", "Advanced", "Challenge"],
            "description": "Exact executable reasoning band of the admitted template version. Use this for an explicit difficulty quota."
          }
        }
      }
    },
    "steps": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": true,
        "properties": {
          "id": {
            "type": "string",
            "required": true
          },
          "uses": {
            "type": "string",
            "required": true
          },
          "pipeline_id": {
            "type": "string"
          },
          "arguments": {
            "type": "object",
            "additionalProperties": true
          },
          "await_terminal": {
            "type": "boolean"
          }
        }
      }
    },
    "inputs": {
      "type": "object",
      "additionalProperties": true,
      "description": "For an authorized S4 calibration pilot on development items, set split=dev and measurement_pilot=true. The pilot adds an eligible dataset receipt. It does not launch model calls."
    },
    "evidence": {
      "type": "string"
    },
    "seed": {
      "type": "integer"
    },
    "split": {
      "type": "string",
      "enum": [
        "train",
        "dev",
        "test",
        "sealed"
      ]
    },
    "service_config": {
      "type": "string"
    }
  },
  "pipeline_run": {
    "soft_timeout_seconds": {
      "type": "integer",
      "description": "Optional checkpoint budget in seconds (1 to 1800, default 300). Resume the same run after its due time."
    },
    "resume_infrastructure": {
      "type": "boolean",
      "description": "Resume a deferred run only after its failed service is available again."
    },
    "plan": {
      "type": "string",
      "required": true
    },
    "run": {
      "type": "string"
    },
    "bindings": {
      "type": "object",
      "additionalProperties": true
    }
  },
  "pipeline_status": {
    "run": {
      "type": "string",
      "required": true
    }
  },
  "pipeline_artifacts": {
    "run": {
      "type": "string",
      "required": true
    },
    "artifact_id": {
      "type": "string"
    },
    "status": {
      "type": "string",
      "enum": [
        "draft",
        "candidate",
        "verified",
        "rejected",
        "superseded"
      ]
    }
  },
  "pipeline_repair_plan": {
    "run": {
      "type": "string",
      "required": true
    },
    "artifact_id": {
      "type": "string"
    },
    "failure_code": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    }
  },
  "pipeline_evaluate": {
    "dataset": {
      "type": "string",
      "required": true
    },
    "partition": {
      "type": "string",
      "enum": ["dev", "test", "sealed", "sealed_test"]
    },
    "template_ids": {
      "type": "array",
      "items": { "type": "string" }
    },
    "predictions": {
      "type": "string"
    },
    "interaction_item": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "step_index": {
      "type": "integer",
      "description": "Positive integer."
    },
    "expected_state_version": {
      "type": "integer",
      "description": "Positive integer."
    },
    "answers": {
      "type": "object",
      "additionalProperties": true,
      "description": "Long-horizon terminal question IDs mapped to the published typed answers."
    },
    "actions": {
      "type": "array",
      "items": { "type": "object", "additionalProperties": true }
    }
  },
  "adapt_capture": {
    "input": {
      "type": "string",
      "required": true
    },
    "simulator": {
      "type": "string",
      "enum": [
        "habitat",
        "libero",
        "carla"
      ]
    },
    "camera": {
      "type": "object",
      "additionalProperties": true
    },
    "regions": {
      "type": "integer"
    },
    "radius": {
      "type": "integer"
    }
  },
  "catalog": {
    "section": {
      "type": "string",
      "enum": [
        "overview",
        "templates"
      ]
    },
    "query": {
      "type": "string"
    },
    "offset": {
      "type": "integer"
    },
    "limit": {
      "type": "integer"
    }
  },
  "status": {},
  "plan": {
    "objective": {
      "type": "string",
      "required": true
    },
    "sources": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "target_items": {
      "type": "integer"
    },
    "notes": {
      "type": "string"
    }
  },
  "evidence": {
    "input": {
      "type": "string",
      "required": true,
      "description": "Source records JSONL with provenance and JSON-pointer selectors."
    }
  },
  "build": {
    "evidence": {
      "type": "string",
      "required": true
    },
    "items": {
      "type": "string",
      "required": true
    }
  },
  "evaluate": {
    "authority": {
      "type": "string",
      "required": true
    },
    "predictions": {
      "type": "string",
      "required": true
    }
  },
  "acquire": {
    "input": {
      "type": "string"
    },
    "url": {
      "type": "string"
    },
    "format": {
      "type": "string"
    },
    "fields": {
      "type": "object",
      "additionalProperties": true
    },
    "media_root": {
      "type": "string"
    },
    "provenance": {
      "type": "string"
    },
    "source_id": {
      "type": "string"
    },
    "limit": {
      "type": "integer"
    }
  },
  "normalize": {
    "input": {
      "type": "string",
      "required": true
    },
    "format": {
      "type": "string"
    },
    "fields": {
      "type": "object",
      "additionalProperties": true
    },
    "media_root": {
      "type": "string"
    },
    "provenance": {
      "type": "string"
    },
    "source_id": {
      "type": "string"
    },
    "limit": {
      "type": "integer"
    }
  },
  "clean": {
    "input": {
      "type": "string",
      "required": true
    },
    "backend": {
      "type": "string",
      "enum": [
        "native",
        "data_juicer"
      ]
    },
    "text_field": {
      "type": "string"
    },
    "require_media": {
      "type": "boolean"
    },
    "operators": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": true
      }
    },
    "min_contrast": {
      "type": "number",
      "description": "Minimum grayscale standard deviation; default 1 rejects near-constant images."
    },
    "min_bright_fraction": {
      "type": "number",
      "description": "Optional fraction of pixels above luminance 16, e.g. 0.5 for well-lit captures."
    }
  },
  "literature": {
    "query": {
      "type": "string"
    },
    "sources": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": true
      }
    },
    "limit": {
      "type": "integer"
    }
  },
  "research_review": {
    "index": {
      "type": "string",
      "required": true
    },
    "claims": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": true
      },
      "required": true
    }
  },
  "design": {
    "spec": {
      "type": "object",
      "additionalProperties": true,
      "required": true
    }
  },
  "score": {
    "items": {
      "type": "string",
      "required": true
    },
    "predictions": {
      "type": "string",
      "required": true
    },
    "model": {
      "type": "string"
    }
  },
  "model_eval": {
    "public_items": {
      "type": "string",
      "required": true
    },
    "items": {
      "type": "string"
    },
    "partition": {
      "type": "string",
      "description": "Select an authorized partition of the authority dataset before model calls. Development calibration uses dev, curriculum_dev or selection_dev."
    },
    "baseline_model": {"type": "string", "description": "Baseline configured model for a paired test or sealed progress comparison."},
    "candidate_model": {"type": "string", "description": "Candidate configured model for the same paired progress comparison."},
    "calibration": {
      "type": "object",
      "additionalProperties": false,
      "description": "Optional small pilot on a committed S4 development candidate or an audited development partition. Specify high and low for independently chosen model cohorts. Omit them for descriptive rates. Complete matched controls are sampled together.",
      "properties": {
        "max_items": {"type": "integer", "default": 24, "description": "Positive maximum question count in the pilot."},
        "high": {"type": "array", "items": {"type": "string"}},
        "low": {"type": "array", "items": {"type": "string"}},
        "anchors": {"type": "array", "items": {"type": "string"}, "description": "Optional existing development item IDs to include with their control groups."},
        "families": {"type": "object", "additionalProperties": true, "description": "Map configured model names to family IDs to group related checkpoints."},
        "min_gap": {"type": "number", "description": "Meaningful cohort difference, greater than zero and at most one."}
      }
    },
    "models": {
      "type": "array",
      "items": {
        "type": "string"
      }
    }
  },
  "baselines": {
    "items": {
      "type": "string",
      "required": true
    },
    "seed": {
      "type": "integer"
    }
  },
  "package": {
    "items": {
      "type": "string",
      "required": true
    },
    "bundle": {
      "type": "string"
    }
  },
  "report": {
    "scores": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "required": true
    }
  },
  "usage": {
    "events": {
      "type": "string",
      "required": true
    }
  },
  "model_infer": {
    "action": {
      "type": "string",
      "enum": [
        "infer",
        "models"
      ]
    },
    "payload": {
      "type": "object",
      "properties": {},
      "additionalProperties": true,
      "description": "OpenAI chat completion request for candidate annotations."
    },
    "timeout_seconds": {
      "type": "integer"
    }
  },
  "habitat": {
    "argv": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "Collector arguments; catalog has examples. Use --help for installed SDK collector options."
    },
    "timeout_seconds": {
      "type": "integer"
    }
  },
  "libero": {
    "argv": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "Collector arguments; catalog has examples. Use --help for installed SDK collector options."
    },
    "timeout_seconds": {
      "type": "integer"
    }
  },
  "carla": {
    "argv": {
      "type": "array",
      "items": {
        "type": "string"
      },
      "description": "Collector arguments; catalog has examples. Use --help for installed SDK collector options."
    },
    "timeout_seconds": {
      "type": "integer"
    }
  }
};
