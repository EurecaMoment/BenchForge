[Chinese translation](README_zh.md)

# SpatialForge Conversation Example

This package keeps the complete compressed DSH conversation in English and a compact set of assets for continuing it with the current BenchForge workspace.

- Workspace root: the BenchForge repository root.
- Scene programs: 3 current accepted scenes: office work area, lounge meeting corner, and study pantry corner.
- Collection records: 10 unique records, one per question template, balanced across train/dev/test as 4/3/3. The same records are mirrored in their capture receipts and source files; they are not additional samples.
- Questions: 25 records, split train/dev/test as 10/7/8, covering all 10 templates. Referenced media and annotation assets are retained.
- The full authority answer library and SFT answer records are not included.

This English edition preserves the session ID, event order, tool argument structure, question IDs, media paths, numeric thresholds and scoring fields. The translated conversation is a display copy of the historical record.

See `sample-manifest.json` for the retained record IDs and paths. The original transfer archive, obsolete run snapshots, and unreferenced scratch assets were removed from this public example package.
