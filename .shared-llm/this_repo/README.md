# Regenerate the openci-tf guides

Edit `layers/llm/this_repo/common/general.md` for both root guides or
`layers/skills/this_repo/openci-tf-pipeline/` for the skill.
Set `KIT` to your llm-config-setup checkout. Use Python 3.10+ with PyYAML.
Run this from the openci-tf root. Skip `just update` here because it deploys.

```sh
(
  set -eu
  for recipe in agents-md/root claude-md/root skills/openci-tf-pipeline; do
    PYTHONDONTWRITEBYTECODE=1 "$KIT/tools/harness.py" compose \
      --shared-llm "$PWD/.shared-llm" --target "$PWD" \
      "$PWD/.shared-llm/this_repo/compose/$recipe.yaml"
  done
  cmp AGENTS.md CLAUDE.md
  test -f .agents/skills/openci-tf-pipeline/SKILL.md
)
```

Review the three outputs and commit them with their sources. Codex reads the
same skill through the tracked relative link in `.agents/skills/`.
