# Opt-in Emacs and AiderDesk clients (macOS)

Both clients talk directly to `http://127.0.0.1:9071/v1`. No MCP, ExHub or global OpenAI settings are replaced. The current Mac uses separate encrypted envless environments `llmproxy-emacs` and `llmproxy-aiderdesk` anchored at `/path/to/private/envless-vault`. Only the selected client token is injected into its curl child. Requires macOS curl with `--variable` and `--expand-header`. Never place tokens in gptel arguments or AiderDesk settings.

For GPTLoad text models select **llmproxy Responses** (native, stateless) or **llmproxy Chat**. The extension preserves native Responses tool choices and reasoning items, while Moark still uses the conversion adapter. See [routing and limits](../migration/ROLLOUT.md). An opt-in paid tool test is `LLMPROXY_SMOKE_MODEL=gpt-5.6-luna node integrations/smoke-aiderdesk.mjs llmproxy-responses --tool`.

## Emacs

The installed copies are `~/.local/bin/llmproxy-emacs-curl` (mode 0700, from `emacs-curl`) and `/path/to/my-llmproxy.el`. The local `my-exhub.el` loads the latter after defining its model capability helpers. Keep the ExHub catalog callback scoped to its own backend, not whichever backend is selected when the callback runs. Requires the existing gptel checkout with curl transport enabled.

- `M-x my/llm-use-llmproxy` selects Qwen3.6 Flash **only in this buffer**. Prefix with `C-u` to select a model.
- `M-x my/llm-refresh-models` reloads the authenticated gateway catalog. It does not replace ExHub's model list.
- `M-x my/llm-use-exhub` returns the buffer to ExHub. The ordinary default stays unchanged.

The curl adapter recognizes the current gptel body and size marker formats, rebuilds only the intended request to the fixed URL and disables proxies and redirects. Recheck a streaming call and a file-backed body when updating gptel. Do not use gptel debugging to capture sensitive prompts.

## AiderDesk Lite

`aiderdesk.ts` installs as `~/.aider-desk/extensions/llmproxy/index.ts`. This extension uses the installed AI SDK packages in `/path/to/aider-desk/node_modules` and the local extension loader. No npm install or settings edits are required on this host. Select **llmproxy Chat** or **llmproxy Responses** in a new Agent task. Existing providers, tasks and settings are not remapped. The app's original Aider CLI and task helper model defaults are independent.

The Responses profile is stateless. It sends previous tool calls rather than stored response references, omits implicit automatic tool choice, and supplies missing SDK event metadata for gateway 0.8.2. Use Chat first for tools. This does not guarantee support for vendor-specific thinking, media, explicit tool choices or every model capability.

After provider registration, check the app's model selector. For authorized live verification only, the following commands incur provider usage and exercise the extension strategy directly, not the UI. The only available tool returns a fixed string.

```sh
bun integrations/smoke-aiderdesk.mjs llmproxy
node integrations/smoke-aiderdesk.mjs llmproxy-responses --tool
```

Rollback: select the prior ExHub-backed model before disabling or removing the extension. Remove only the `aiderdesk-responses` rule if revoking the extra permission, validate the candidate, then use admin reload. Do not reset the entire gateway configuration or restart an active session.
