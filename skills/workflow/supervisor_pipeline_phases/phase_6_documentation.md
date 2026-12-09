# Phase 6 — Generate Workflow_Documentation.md

- LEDGER: Call read_state_ledger — use it as the primary source for the documentation.
- Use the workflow_documentation SKILL to create a markdown file that documents the entire workflow. 
- Always do this before generating the QA checklist, as the documentation is a key piece of evidence for the checklist.
- LEDGER: Call update_state_ledger(phase="6", step="workflow_documentation", status="completed", details="Saved Workflow_Documentation.md")
- PIPELINE (only when AUTOMATIC PIPELINE COMPILATION is ON, or the user asked for a pipeline): Then call export_pipeline(project_root, steps=[...]) with ONLY the final scripts in run order, so the user can re-run the analysis without you. On ERROR fix the step list and call it again.
- Tell the user the path of run_pipeline.sh and that the "Run Pipeline" button starts it.
