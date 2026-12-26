---
name: fast-qwen
description: Use the configured FastQwen dialogue or annotation model to understand BenchForge model queries, inference inputs, outputs, and prediction boundaries; not for starting or modifying model services.
---

# FastQwen

FastQwen can serve as a DSH dialogue model and also provide the annotation model role for BenchForge.
The current conversation is invoked by DSH model routing; do not invoke the annotation model again to continue the conversation.
Annotated roles may be overridden by other models; do not claim that a specific inference was completed by Qwen based solely on this Skill's name.

## Tools and capabilities

If model tools are available, use `benchforge_model_infer`. In DSH, use the primary model and inference tier selected in the current session.
Independent CLI calls use `roles.annotation` from the deployment configuration. Tools do not accept arbitrary server addresses, credentials, or model switching parameters.
Report gaps if tools are unregistered or the current model is unconfigured; do not read `third_party`, configuration files, or credentials.

| Parameter | Meaning |
| --- | --- |
| `workspace` | The workspace bound to the current DSH session, validated by the host. |
| `action` | `models` queries the configuration endpoint for the model list; `infer` requests inference. |
| `payload` | The OpenAI Chat Completions request content for `infer`, including `messages`. Tools send text and images according to the current model's interface. |
| `timeout_seconds` | HTTP request wait time, default 300 seconds; not the number of output tokens or context size. |

```json
{"workspace":"<current session workspace>","action":"models"}
```

```json
{"workspace":"<current session workspace>","action":"infer","payload":{"messages":[{"role":"user","content":"Based on the following provided observation records, propose semantic annotation suggestions and list uncertain items: <actual records>"}]}}
```

Multimodal inputs use the message format actually supported by the model. Standard server file paths are not automatically converted to images;
Only provide valid content references for approved images. The `models` list does not guarantee vision, maximum context length, or availability of specific reasoning tiers.
Use the configured default inference intensity; do not guess or lower tiers, and do not reduce user requirements to bypass input errors.
This adapter reads the complete JSON response and does not use `stream:true`.

## Initial and refined versions of the reference image scene

Read the user’s original image or generate a FLUX reference from the reviewed S1 design. Qwen uses standard mode to freely build a complete PBR environment in Three.js, autonomously deciding geometry, textures, lighting, and camera. Use the Three.js preview and reference images in benchforge_task_code to compare and centrally fix visible defects. When asset lookup or refinement is needed, first describe object position, contour, scale, openings, and materials based on the reference image, then call SAM3, DA3, asset library, or TRELLIS as needed.

Publish stable object IDs, meshes, and cameras after scene finalization. Existing formal collection verifies actual coverage, physical state, and scene products using the same original design and version. Model predictions only assist in construction and refinement.

## Results and failures

The synchronous call returns `service_result`, including `evidence_kind: "model_prediction"`,
`gt_written: false`, peripheral tools also return operation receipts within the workspace. Save actual responses and input sources;
Report model, usage, and finish_reason in the response only if present; do not fabricate counts.

Predictions can only assist in annotation and repair, not rewrite simulation ground truth or replace scene acceptance. Summarize known issues in the same batch before requesting,
Avoid repeated trial-and-error per object; preserve completed results if output is truncated, then continue with independent tasks.
For parameter or image format errors, first check responses and actual tool contracts; connection errors are for maintainers, do not inspect source code yourself,
Start services or modify routing. Timeouts do not prove the service did not execute; record the possibility of duplicate inference before retrying.
