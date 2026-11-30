# Dispatch and retry

Use `list_agents` to see available profiles. Use a coder for implementation, a reviewer to assess an existing candidate, a researcher to gather evidence, and a verifier to check an outcome. Profiles supply model, system prompt, check, budget and task type defaults. Explicit arguments override those defaults.

- Give `start_task` a short title and a Markdown goal that defines done. It returns task and job IDs. The node defaults to the MCP server's node. Use a registered repo and a lane name with lowercase letters, digits, dots, underscores or hyphens for an isolated `lane/<name>` worktree. A read-only profile can use a repo alone to inspect its configured main line.
- The model defaults to `cursor-sol` without a profile. Use an executor template, `harness:<gateway-model>`, or `auto` to route coder lanes by languages named in the plan. Use `plan_with` to run a short read-only CLI plan before coding.
- A check script runs after the worker and passes on exit 0. Without a supplied or profile check there is no check. The final check window defaults to 600 seconds and fits within the job's seconds budget. Set `project_id` to charge the project and add `context=["decision_log"]` to include its decision log.
- Budget keys are `turns`, `tool_calls`, `usd` and `seconds`. Zero denotes unlimited where supported. Unless the profile supplies a budget, the turn default is 120 for harness coder jobs and 300 otherwise. Seconds default to and are capped at 3600.
- Use a stable `dispatch_id` of 1–128 characters from `A-Z a-z 0-9 . _ : -`. If submission is uncertain, call `find_task` with that ID. Reuse the ID only for the identical request.

Use `retry_task` once on an ended, unsuccessful job. It prepends evidence from the prior attempt to the goal and refuses jobs that passed their check. It keeps the prior model unless you supply another executor template or `harness:<gateway-model>`. After `provider_edit_refused`, it can automatically select the next available profile fallback. If the chosen model is usage-limited, the retry is refused by default. Set `allow_fallback=true` to follow the profile fallback chain and inspect the reported `model_fallback`.
