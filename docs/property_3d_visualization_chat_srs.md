# Software Requirements Specification: Property 3D Visualization Chat

**Status:** Draft for product and technical review
**Version:** 1.0
**Date:** 2026-12-22

## 1. Purpose

Specify an LLM chat workflow that converts an existing flat floorplan and a set of property photographs into an editable, photorealistic 3D visualization and a navigable walkthrough. The chat helps the user iteratively inspect and refine the result. It is a visualization aid, not a source of construction-ready drawings or professional certification.

The workflow follows the staged approach in [Architectural visualization with Astra](https://developers.openai.com/blog/architectural-visualization-with-astra): establish the brief, review the plan, build and inspect the editable Blender scene, then prepare a real-time walkthrough after the scene has been validated. The article demonstrates procedural Blender scene authoring, repeated render inspection and correction, and an Unreal Engine 5 export pipeline with collision and interaction support.

## 2. Goals and non-goals

### 2.1 Goals

- Preserve the supplied floorplan's topology and dimensions where known.
- Use property photos to infer and represent finishes, fixtures, furniture, and visual character while marking uncertain inferences.
- Produce a detailed editable 3D scene, photorealistic stills, and a first-person navigable experience.
- Let users direct the process through natural-language chat, review milestones, and request changes without losing prior approved versions.
- Detect and report geometry, scale, material, and navigation issues before presenting a deliverable as ready.

### 2.2 Non-goals

- Generate permit, structural, MEP, fire-safety, or construction documentation.
- Claim that photo-based inferences are verified measurements or that the scene is a survey-grade as-built model.
- Replace a licensed architect, surveyor, or other qualified professional.
- Automatically publish property imagery or identifiable personal information to third-party services without the user's configured authorization.

## 3. Users and primary use case

**Primary user:** A property owner, agent, designer, or prospective buyer with a floorplan and photographs, but without 3D modeling expertise.

**Primary use case:** The user starts a chat, uploads a floorplan and room photos, describes the desired degree of fidelity and presentation style, reviews an interpreted plan and uncertainty list, approves a 3D draft, iterates on renders and details, then receives a navigable walkthrough and exportable assets.

## 4. Inputs and outputs

### 4.1 Inputs

- Floorplan as PDF, raster image, or supported vector format.
- Optional `.p7m` cadastral documents and typed cadastral parcel references.
- One or more property photographs, preferably associated with a room or viewpoint.
- Optional known dimensions, ceiling heights, orientation, room labels, and measurement annotations.
- Optional original cadastral documents in `.p7m` format and user-entered cadastral references including province, cadastral municipality, land/building type, sheet, parcel, and subaltern.
- Optional style, furnishing, lighting, and staging instructions.
- User decisions resolving ambiguities discovered during plan/photo analysis.

### 4.2 Outputs

- Interpreted floorplan with rooms, openings, dimensions, and confidence/unknown markers.
- Editable Blender project and source-generation scripts/assets.
- Preview renders followed by agreed final still images.
- A packaged navigable walkthrough, preferably browser-accessible where feasible; otherwise a clearly identified desktop package.
- A summary of assumptions, unresolved uncertainties, known limitations, and generated files.

## 5. User workflow and approval milestones

1. **Create project:** Chat explains accepted input types and asks for the floorplan, photos, and any known measurements or goals.
2. **Analyze inputs:** System extracts a candidate room graph, dimensions, openings, and photo-to-room associations. It asks focused questions for material ambiguities and labels uncertain interpretations.
3. **Plan review:** Chat presents a legible 2D interpretation and a list of assumptions. User confirms or edits room connectivity, openings, scale, and key dimensions before 3D construction.
4. **Blockout review:** Generate a low-detail 3D model and representative views. User approves the layout/scale or requests changes.
5. **Detail and render iteration:** Add furnishings, materials, lighting, and photographed features. Render previews, inspect them, fix visible defects, and let the user direct subsequent changes.
6. **Walkthrough review:** Export the approved scene to the real-time target, configure a human-scale player, collision, start location, and navigation. User tries routes and reports issues.
7. **Delivery:** Package approved scene, walkthrough, stills, and an assumption/limitations report. Preserve prior approved versions for rollback.

The system must not silently proceed past plan or blockout review when a material ambiguity could change room connectivity, dimensions, or the user's intended result. The user may explicitly choose an approximate interpretation.

### 5.1 SISTER input workflow

The shared `property_3d.html` page keeps both steps mounted so that switching
steps preserves selected files. The `/floor-plan` route opens `floor_plan.html`.
The `/property-3d` route opens `3d_property_visualisation.html` directly.
Users who start there can configure both engines before selecting the source
in step 1. The two screens cover input preparation in milestone 1.

1. Select a PDF, PNG or JPEG floorplan. The optional area check uses a PDF,
   calibration and room JSON files, and optionally a visura. Changing the
   inputs invalidates the displayed comparison. A cadastral outline is an
   alternative source for exterior geometry only.
2. Add photos, room labels, measured dimensions and modeling assumptions.
   Returning to step 1 preserves these fields in the current page. Download
   the source, photos, project manifest and applicable calibration, room and
   comparison data as a ZIP. The original visura stays out of the archive.

The ZIP contains original `.p7m` files and the entered cadastral references as source information. Before export, SISTER can search its archived successful property visure by province, municipality, sheet, parcel, and cadastre type, then include a matching request reference and extracted surface in the manifest. This avoids requiring the user to prepare JSON when the response is already stored. The JSON visura field remains an optional input to the separate area checker. Uploaded `.p7m` documents are retained as source files without parsing them in this workflow.

The ZIP also contains two authoring specifications referenced by `project.json`.

| File | Inputs for the modeling workflow |
| --- | --- |
| `blender.json` | Wall thickness in meters, furnishings, finishes, lighting, renderer, resolution, samples, lens, camera height, optional tour duration at 30 fps and FBX export intent |
| `unreal_engine_5.json` | Target platform, graphics quality, indirect lighting, first-person controls, start location, eye height in centimeters, movement speed in cm/s, collision and interactions |

Both specifications use the same eye height. Input defaults are editable
assumptions. A downstream authoring script must interpret these JSON files
to create native Blender and Unreal projects.

The current draft lives in the open page and is lost on reload. Downloading
the archive does not approve the plan or create a model. Persistent projects,
chat, interpretation, rendering and navigation remain subsequent work.

## 6. Functional requirements

### FR-1 Project and chat state

- Maintain a project-scoped conversation, input manifest, decisions, assumptions, generated artifacts, and approval state.
- Every generation or revision must reference the input and scene version from which it was created.
- Support resuming a project and comparing revisions.

### FR-2 Floorplan interpretation

- Read supported floorplan uploads and identify candidate walls, room boundaries, doors, windows, labels, and dimension annotations.
- Build an editable room/connectivity representation that can be shown to the user before modeling.
- Use an explicit scale reference when available. If absent, ask for a measurement or present a visibly labeled estimated scale.
- Represent uncertain, occluded, or conflicting features as unresolved items rather than asserting exact values.
- Allow the user to correct labels, dimensions, wall locations, and opening locations through chat or a visual editor.

### FR-3 Photo interpretation and association

- Let users label photos by room/view or ask the chat to propose associations.
- Infer candidate materials, colors, fixtures, and furniture from photos and provide a reviewable mapping to rooms/features.
- Distinguish observed visual evidence from inferred or stylistic additions.
- Do not infer hidden dimensions from a photograph as certain measurements.

### FR-4 Scene generation

- Generate a structured, editable Blender scene with separate, named architectural, furniture, fixture, light, camera, and imported-asset collections.
- Preserve the approved plan's room adjacency and openings; make any intentional deviation explicit and obtain user approval.
- Use physically plausible scene units, wall thicknesses, floor/ceiling heights, and opening clearances based on supplied or user-approved values.
- Create close-view-ready geometry and materials for visible focal areas, while allowing detail level to be configured to balance quality and performance.
- Use referenced external assets only when licensing and source metadata can be recorded; otherwise generate or use permitted assets.

### FR-5 Iterative visual quality control

- Produce draft renders at agreed viewpoints and allow the user to request revisions in natural language.
- Inspect previews for visible defects such as intersections, incorrect openings, shading artifacts, inconsistent texture scale, awkward framing, or implausible lighting; revise and rerender where possible.
- Provide both rendered views and a geometry-focused/neutral-material view so layout and surfaces can be assessed separately.
- Report checks performed and issues that remain; do not treat automated checks as proof of architectural correctness.

### FR-6 Walkthrough generation

- Create a real-time walkthrough from the approved scene with a human-scale starting position, free look, and standard movement controls.
- Include collision on walkable floors and blocking geometry; avoid making non-obstacle decorative items unexpectedly impassable.
- Validate at least one route through each accessible room and report disconnected or blocked routes.
- Where supported, expose contextual interactions for modeled doors, drawers, and lights, with their moving parts and contents attached to the correct assembly.
- Clearly identify the walkthrough platform and its hardware/runtime requirements.

### FR-7 Delivery and exports

- Provide the native Blender project and required source assets/scripts.
- Provide final stills and the walkthrough package; optionally provide a rendered camera tour.
- Keep unit, axis, material, and texture transformations documented during engine export.
- Include a manifest with filenames, formats, scene version, input references, and license/source notes for external assets.

### FR-8 Privacy and control

- Restrict project inputs and outputs to the project’s authorized users.
- Explain when files are sent to external model, rendering, or asset services and follow configured retention/deletion policy.
- Provide project deletion and artifact download controls.

## 7. Quality and operational requirements

### NFR-1 Fidelity and uncertainty

- The plan review must separate user-supplied facts, machine interpretations, and creative additions.
- Every material unresolved ambiguity must appear in the final assumptions report.
- The system must not label outputs “as-built,” “code compliant,” or “construction ready” unless independently verified through an appropriate professional workflow.

### NFR-2 Visual quality

- Final stills should use a physically based renderer, suitable lighting and materials, and sufficient sampling/denoising for the agreed output resolution.
- Materials must use plausible real-world texture scale; repeated surfaces should not show obvious stretching or inconsistent grain.
- Preview settings should be faster than final settings and previews must be labeled as such.

### NFR-3 Performance and robustness

- Long generation, rendering, and packaging tasks must expose progress and recoverable failure details in chat.
- Autosave or checkpoint the scene before major rebuilds and retain the last approved version.
- Walkthrough performance targets must be agreed against target devices and scene complexity; the system should offer a reduced-detail package when required.

### NFR-4 Usability and accessibility

- Chat must explain the next decision in plain language and avoid requiring Blender or Unreal knowledge.
- Plan and render review interfaces must support zoom and clear labels; color must not be the only indication of uncertainty or approval.
- Walkthrough controls and available accessibility options must be documented.

## 8. Acceptance criteria

1. Given a floorplan with a scale reference, the system produces a room/opening interpretation and asks the user to confirm it before detailed modeling.
2. Given an unscaled floorplan, the system requests a reference measurement or labels the generated scale as estimated and prevents it being represented as verified.
3. Given room photographs, the user can review and correct each proposed photo-to-room association and material/fixture inference.
4. After plan approval, the 3D blockout preserves approved room connectivity and openings; any detected mismatch is surfaced before final detailing.
5. The user can request a visual revision in chat and receive an updated preview while retaining access to the prior approved version.
6. Deliverables include editable Blender scene files, final stills, a walkthrough package, and an assumptions/limitations manifest.
7. The walkthrough has a usable start point, supports movement through all intended accessible rooms, and reports blocked or disconnected routes found during validation.
8. The delivered documentation clearly states that the visualization is not construction or compliance documentation.

## 9. Core data concepts

- **Project:** owner/access policy, conversation, current stage, and artifact history.
- **InputAsset:** uploaded file, type, checksum, metadata, access controls, and optional room/view label.
- **PlanFeature:** room, wall, opening, dimension, or annotation with source, value, and confidence/status.
- **PhotoObservation:** visually observed candidate feature, linked photo region, room association, and confidence/status.
- **Decision:** user confirmation, correction, or accepted approximation with timestamp and related feature.
- **SceneVersion:** source scene, generation settings, parent version, validation results, and approval state.
- **Artifact:** render, project file, walkthrough package, report, or asset with format and scene-version linkage.

## 10. Risks and mitigations

- **Unscaled or distorted plans:** request a known measurement, detect possible perspective/skew, and disclose residual uncertainty.
- **Photos omit important sides or spaces:** ask for missing viewpoints and avoid inventing unseen features as factual.
- **Conflicting photos and plan:** present the conflict for user resolution and preserve the selected evidence.
- **LLM or procedural geometry errors:** use staged review, geometry checks, preview renders, and user approval checkpoints.
- **Renderer/engine differences:** inspect matching views after export and disclose approximated materials or lighting.
- **Oversized scenes:** use instances, level-of-detail choices, and performance profiles for target hardware.
- **Privacy/licensing:** keep source traceability, access controls, retention controls, and asset license metadata.

## 11. Traceability to the reference article

| Article practice | Requirement application |
|---|---|
| Review and evolve a floorplan before building the larger house | FR-2, workflow steps 2–3 |
| Preserve an existing scene and build from an approved plan | FR-1, FR-4, workflow steps 3–4 |
| Author editable geometry, furniture, materials, lights, and cameras in Blender | FR-4, FR-7 |
| Inspect renders and neutral geometry views, then correct defects | FR-5 |
| Export evaluated geometry and scene/material/light metadata to Unreal | FR-6, FR-7 |
| Add a human-scale player, collision, route checks, and optional interactions | FR-6 |
| Keep visualization distinct from professional construction review | Purpose, non-goals, NFR-1 |

## 12. Open product decisions

- Should the first release target browser walkthrough delivery, desktop Unreal packaging, or both?
- Which floorplan formats and maximum input sizes are required at launch?
- What resolution and number of final stills are included by default?
- Are furniture and staging intended to reflect only photographed contents, or may users request proposed replacements?
- What project retention period and external processing providers are acceptable?
- Which target devices define walkthrough performance acceptance?
