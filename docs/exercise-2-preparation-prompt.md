# Prepare Homework 6 — Extend the Existing Inventory Agent

I am starting Homework 6, which extends the inventory agent built in Homework 5.

My existing repository is:

[https://github.com/mai3399-blip/AI-agent-HW5](https://github.com/mai3399-blip/AI-agent-HW5)

Use the latest improved version from the `exercise-1-preparation` branch, commit `659f078`, as the starting point.

## 1. Create a separate Homework 6 workspace

Inside the existing `AI Agent Course` parent directory, create a new sibling directory:

`AI-agent-HW6`

Create it from the existing Homework 5 Git repository, preserving its Git history.

Do not modify, rename, delete, or overwrite the original `AI-agent-HW5` directory or repository.

Create a separate GitHub repository named `AI-agent-HW6` and configure the new workspace to push only to that repository.

Keep the original Homework 5 repository available as an upstream reference.

Verify the Git remote configuration before pushing anything.

## 2. Preserve the improved baseline

Use commit `659f078` as the baseline for Homework 6.

Preserve:

- All original database migrations.
- All original Python source files.
- All 13 existing model-facing tools.
- The existing LangGraph agent.
- PostgreSQL conversation persistence.
- All existing database constraints.
- The improved Colab notebook.
- Python 3.12 and 3.13 compatibility.
- Pinned dependencies.
- The improved scenario runner.
- The improved readable scenario reports.
- Complete sanitized execution traces.
- All existing tests.
- Historical scenario results.
- The original four instructor-provided prompts.

The educational Academy in `bonus/` is not part of Homework 6. It may be excluded from the new working tree, but must remain untouched in Homework 5.

Do not change the existing business logic during this preparation step.

## 3. Follow the Homework 6 instructor requirements

Homework 6 extends the existing inventory agent rather than rebuilding it from scratch.

Review the provided `exercise-instructions.pdf` if it is available.

The five tasks must be implemented in order, in a dedicated development branch.

Create a branch named:

`exercise-2-development`

Keep the copied baseline available in the new repository's main branch.

The upcoming tasks are:

1. Gradio UI.
2. Sales continue over time.
3. Random supplier messages.
4. Arrival-aware inventory planning.
5. Purchase order cancellation.

Do not implement any of these tasks yet.

Preserve prompts 01–04 exactly as provided by the instructor.

Save this preparation prompt separately from the numbered implementation prompts.

The next implementation prompt will be saved in `prompts/05-gradio-ui.txt`.

After each future task, we must run:

`python -m pytest -q`

We must also regenerate and validate the notebook after each task.

## 4. Supabase safety

The instructor requires us to extend our existing Supabase project.

Inspect the existing configuration and migration history without exposing credentials.

Do not create, delete, reset, or modify any hosted Supabase project during this preparation step.

Do not apply migrations.

Do not change the hosted database schema or simulation state.

Before any future database changes, we will explicitly decide how to isolate Homework 6 from Homework 5 while respecting the instructor's requirements.

Never use the instructor's Supabase project.

Never copy credentials into source files, Git history, prompts, documentation, or notebook outputs.

## 5. Baseline verification

Before implementing Homework 6:

- Verify that the copied source matches the improved Homework 5 baseline.
- Run the existing test suite.
- Use an isolated PostgreSQL database for integration tests.
- Verify Python 3.12 and 3.13 compatibility where available.
- Validate the existing notebook.
- Verify that notebook outputs and execution counts are cleared.
- Verify that no credentials are committed.
- Verify that the original Homework 5 repository remains unchanged.

Do not rerun paid live model scenarios or modify the hosted simulation.

## 6. Documentation and delivery

Update the new repository README to explain that Homework 6 extends Homework 5.

Preserve historical Homework 5 documentation and distinguish it from future Homework 6 results.

Push the copied baseline and the new development branch to the new Homework 6 repository.

Report:

- Local directory path.
- New GitHub repository URL.
- Baseline commit.
- Development branch.
- Git remote configuration.
- Test results.
- Notebook validation results.
- Confirmation that Homework 5 remains unchanged.
- Confirmation that no hosted Supabase changes were made.
- Any outstanding verification or limitations.

Stop after preparation and wait for my next prompt.

Do not start Task 1 yet.
