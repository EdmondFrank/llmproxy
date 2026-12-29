# Opt-in Emacs and AiderDesk clients (macOS)

These examples talk directly to an llmproxy gateway (default `http://127.0.0.1:9071/v1`) without replacing your other providers or global OpenAI settings. They use [`envless`](https://github.com/biliboss/envless) to inject a scoped gateway client token into a child `curl` process only; the editor or AI SDK never receives the token.

Requirements: macOS `/usr/bin/curl` with `--variable` and `--expand-header`, `envless` on `PATH` (or under `~/.cargo/bin`), and an envless environment holding `LLMPROXY_EMACS_TOKEN` or `LLMPROXY_AIDERDESK_TOKEN` (for example via `envless init` and `envless set LLMPROXY_EMACS_TOKEN --env=llmproxy-emacs` inside your vault directory). Never place tokens in gptel arguments, shell command lines, or AiderDesk settings.

### Shared environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLMPROXY_BASE_URL` | `http://127.0.0.1:9071/v1` | Gateway base URL ending in `/v1` (HTTPS, or literal `http://127.0.0.1`). Used by `aiderdesk.ts` and `emacs-curl`. |
| `LLMPROXY_ENVLESS_ROOT` | `ENVLESS_ROOT`, else envless default | Vault root directory passed to `envless`. |
| `LLMPROXY_ENVLESS_BIN` | `envless` on `PATH`, else `~/.cargo/bin/envless` | Path to the `envless` binary. |
| `LLMPROXY_EMACS_ENV` | `llmproxy-emacs` | envless scope supplying `LLMPROXY_EMACS_TOKEN`. |
| `LLMPROXY_AIDERDESK_ENV` | `llmproxy-aiderdesk` | envless scope supplying `LLMPROXY_AIDERDESK_TOKEN`. |
| `LLMPROXY_AIDERDESK_PACKAGE_JSON` | Resolve relative to the script | `package.json` used to resolve `ai`, `@ai-sdk/openai`, and `@ai-sdk/openai-compatible`. |

For native OpenAI-compatible models that support stateless Responses well, select **llmproxy Responses** in AiderDesk; for models that require Chat translation, select **llmproxy Chat**. The extension treats model IDs matching `gpt-*` or `gpt-reserve` as native Responses (`nativeGpt` in `aiderdesk.ts` — adjust that predicate to match your upstream model names). Other IDs use stateless Responses-to-Chat conversion at the extension layer.

## Emacs (gptel)

Copy `emacs-curl` somewhere on disk and make it executable (mode `0700`), then load `my-llmproxy.el` from your Emacs configuration. Requires `gptel` with curl transport enabled.

```elisp
(add-to-list 'load-path "/path/to/llmproxy/integrations")
(require 'my-llmproxy)
(setq my/llm-curl (expand-file-name "~/.local/bin/llmproxy-emacs-curl")) ; your installed copy
(setq my/llm-host "127.0.0.1:9071" my/llm-protocol "http")
```

If `emacs-curl` is not in `~/.local/bin/llmproxy-emacs-curl`, set `LLMPROXY_CURL_WRAPPER` in Emacs's environment or `my/llm-curl` directly. Make sure `LLMPROXY_BASE_URL` and `LLMPROXY_EMACS_ENV` in Emacs's process environment match the host and scope you configure.

- `M-x my/llm-use-llmproxy` selects `my/llm-default-model` **only in the current buffer**. Prefix with `C-u` to pick a model from the authenticated gateway catalog.
- `M-x my/llm-refresh-models` reloads the authenticated gateway catalog without replacing other backends.
- `M-x my/llm-use-previous-backend` returns the buffer to the non-llmproxy backend and model it had before `my/llm-use-llmproxy`. (`my/llm-use-exhub` is kept as a compatibility alias.)

Optionally set `my/llm-model-capabilities` (an alist mapping model ID strings to gptel property plists such as `(:tool-use t)`) if you want gptel to expose tools or vision for specific models. Without it, models are plain symbols and tool use follows gptel defaults.

The curl adapter rebuilds only the intended request to `LLMPROXY_BASE_URL` and disables ambient proxies and user curl config files. Do not enable gptel debugging in a way that captures prompts.

## AiderDesk Lite

The adapter gives generation requests 630 seconds, leaving 30 seconds beyond
the gateway's default total deadline. Model discovery uses 8 seconds. If the SDK
reports a failed HTTP 200 response, check the adapter's stream warning and the
private gateway access log. The adapter reports only elapsed time, stage and
transport exit information, never subprocess stderr. Do not automatically retry
an interrupted generation.

Install `aiderdesk.ts` as `~/.aider-desk/extensions/llmproxy/index.ts` (or your AiderDesk extension directory). The extension resolves `@ai-sdk/openai` and `@ai-sdk/openai-compatible` from `LLMPROXY_AIDERDESK_PACKAGE_JSON` when set, otherwise relative to the extension. If the packages are not available there, point `LLMPROXY_AIDERDESK_PACKAGE_JSON` at a `package.json` whose `node_modules` contains those packages.

Select **llmproxy Chat** or **llmproxy Responses** in a new Agent task. Existing providers, tasks and settings are not remapped.

The Responses profile is stateless: it sends prior tool calls rather than stored response references, omits implicit automatic tool choice, and supplies missing SDK event metadata for converted Responses streams. Use Chat first for models whose tool semantics you have not verified. This does not guarantee support for vendor-specific thinking, media, explicit tool choices or every model capability.

For an opt-in paid tool test (makes real provider requests and incurs usage):

```sh
LLMPROXY_SMOKE_MODEL=<your-model-id> bun integrations/smoke-aiderdesk.mjs llmproxy --tool
LLMPROXY_SMOKE_MODEL=<your-model-id> node integrations/smoke-aiderdesk.mjs llmproxy-responses --tool
```

The test also honors `LLMPROXY_BASE_URL`, `LLMPROXY_AIDERDESK_PACKAGE_JSON`, and `LLMPROXY_ENVLESS_ROOT`. Note that `smoke-aiderdesk.mjs` is run outside AiderDesk, so `LLMPROXY_AIDERDESK_PACKAGE_JSON` must also provide `jiti`, `ai`, and the `@ai-sdk/*` packages (a source checkout of AiderDesk does).

To revoke access, remove or narrow the corresponding client model or route permissions and use validated admin reload (or restart). Do not reset the entire gateway configuration.
