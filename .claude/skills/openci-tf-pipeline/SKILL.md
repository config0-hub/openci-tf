---
name: openci-tf-pipeline
description: Trace openci-tf pipeline plans, drift, PR approval and apply or destroy checkpoints when folder order or results look wrong.
---

# Trace an openci-tf pipeline

Follow one folder at the pinned PR head. Use `docs/PIPELINES.md` for the commands
and `docs/APPLY.md` for the checks. The test files below live in `tests/unit/`.

1. **Find the folder.** Match `.openci_tf/pipelines/<name>.yaml` to the folder's
   `.openci_tf/config.yaml`. In `src/domain/config/outer_state.py`, a destroy
   preview reverses steps but keeps each parallel group in order. The Map in
   `infra/deploy/modules/openci_tf/step_function.tf` can start folders from
   different steps together. Compare `test_pipeline_read_fan_out.py`.
2. **Check the result.** In `src/domain/cmd_builder/script_generator.py`, plan
   saves `plan.tfplan` and `tf plan --destroy` saves `destroy.plan.tfplan`.
   Drift runs plan with `-detailed-exitcode`. Exit 2 means changes, 0 means clean.
   Missing results stay unknown. See `test_drift_registry_contract.py`.
3. **Check approval.** Follow `src/services/intent/create.py` into
   `src/domain/intent/gates.py`. Check account `enable_apply`, folder
   `apply.allow` or `destroy.allow` and PR review when `require_approval` is set.
   The current and remaining folders need fresh plans from one run.
4. **Follow confirmation.** `src/services/intent/confirm.py` checks the PR head
   and pins before using the single-use token. Each checkpoint applies one saved
   plan. `src/domain/config/pipeline.py` flattens parallel groups before reversing
   the full list for destroy. Plan again after each successful checkpoint before
   requesting the next. See `test_intent_helpers.py` and `test_pipeline_mutation_checkpoints.py`.
