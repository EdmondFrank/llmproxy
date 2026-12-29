// AiderDesk Lite extension. The SDK gets no real key: only the scoped curl
// child expands the bearer header, after choosing a validated gateway endpoint.
import { spawn } from 'node:child_process';
import { createRequire } from 'node:module';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { Readable } from 'node:stream';

const home = homedir();
// Override when AiderDesk is checked out elsewhere or installed globally.
const sdk = createRequire(
  process.env.LLMPROXY_AIDERDESK_PACKAGE_JSON ?? import.meta.url,
);
const base = (process.env.LLMPROXY_BASE_URL ?? 'http://127.0.0.1:9071/v1').replace(/\/+$/, '');
const parsedBase = new URL(base);
if (
  (parsedBase.protocol !== 'https:' &&
    !(parsedBase.protocol === 'http:' && parsedBase.hostname === '127.0.0.1')) ||
  base !== parsedBase.origin + '/v1' ||
  parsedBase.username ||
  parsedBase.password ||
  parsedBase.pathname !== '/v1' ||
  parsedBase.search ||
  parsedBase.hash
) {
  throw new Error('LLMPROXY_BASE_URL must be an HTTPS URL or loopback HTTP URL ending in /v1');
}
const nativeGpt = (id: string) => id === 'gpt-reserve' || /^gpt-[0-9]/.test(id);
const endpoints = new Set(['/models', '/chat/completions', '/responses']);

async function gateway(url: string | URL | Request, init: RequestInit = {}): Promise<Response> {
  const path = String(url).slice(base.length);
  if (!endpoints.has(path) || String(url) !== base + path) throw new Error('Unexpected llmproxy endpoint');
  const signal = init.signal ?? undefined;
  signal?.throwIfAborted();
  const scope = process.env.LLMPROXY_AIDERDESK_ENV ?? 'llmproxy-aiderdesk';
  const args = [
    'exec',
    `--env=${scope}`,
    '--',
    '/usr/bin/curl',
    '-q',
    '--globoff',
    '--silent',
    '--no-buffer',
    '--noproxy',
    '*',
    '--connect-timeout',
    '4',
    '--max-time',
    path === '/models' ? '8' : '630',
    '--variable',
    '%LLMPROXY_AIDERDESK_TOKEN',
    '--expand-header',
    'Authorization: Bearer {{LLMPROXY_AIDERDESK_TOKEN}}',
    '--dump-header',
    '-',
  ];
  let body: string | undefined;
  let converted = false;
  const createdAt = Math.floor(Date.now() / 1000);
  if (path !== '/models') {
    if (init.method !== 'POST' || typeof init.body !== 'string') throw new Error('Expected a JSON POST');
    body = init.body;
    if (path === '/responses') {
      const request = JSON.parse(body);
      converted = !nativeGpt(request.model);
      // The SDK emits the implicit default with tools. Preserve explicit choices.
      if (converted && request.tool_choice === 'auto') delete request.tool_choice;
      // This provider is stateless. Do not ask the gateway to look up previous output.
      if (converted && Array.isArray(request.input))
        request.input = request.input.filter((part: { type: string }) => part.type !== 'reasoning');
      body = JSON.stringify(request);
    }
    args.push('--header', 'Content-Type: application/json', '--data-binary', '@-');
  }
  // The SDK only sees a dummy key; envless injects the scoped client token solely into curl.
  const envlessBin = process.env.LLMPROXY_ENVLESS_BIN ?? 'envless';
  const env: NodeJS.ProcessEnv = {
    HOME: home,
    PATH: [join(home, '.cargo/bin'), process.env.PATH ?? '/usr/bin:/bin'].join(':'),
  };
  const vaultRoot = process.env.LLMPROXY_ENVLESS_ROOT ?? process.env.ENVLESS_ROOT;
  if (vaultRoot) env.ENVLESS_ROOT = vaultRoot;
  if (process.env.SOPS_AGE_KEY_FILE) env.SOPS_AGE_KEY_FILE = process.env.SOPS_AGE_KEY_FILE;
  const child = spawn(envlessBin, [...args, base + path], {
    env,
    stdio: ['pipe', 'pipe', 'ignore'],
    detached: true,
  });
  const started = Date.now();
  // Never forward subprocess stderr: it may include vault or endpoint details.
  let inputFailed = false;
  const finished = new Promise<string | undefined>((resolve) => {
    child.once('error', () => resolve('could not start transport'));
    child.once('close', (code, killedBy) => {
      if (killedBy) return resolve(`transport terminated by ${killedBy}`);
      if (code === 0) return resolve(undefined);
      const reason = code === 7 ? 'connection failed' : code === 28 ? 'timed out' :
        code === 18 ? 'partial transfer' : 'transport failed';
      resolve(`${reason} (exit ${code})`);
    });
  });
  async function checkTransport(stage: 'headers' | 'response stream') {
    const failure = await finished;
    signal?.throwIfAborted();
    if (failure || inputFailed) {
      const detail = inputFailed ? `stdin failed; ${failure ?? 'transport closed'}` : failure;
      const message = `llmproxy ${stage} after ${Date.now() - started}ms: ${detail}`;
      // The SDK may wrap a body error as "Failed to process successful response".
      if (stage === 'response stream') console.warn(message);
      throw new Error(message);
    }
  }
  function cancel() {
    if (child.pid && child.exitCode === null && child.signalCode === null) {
      try {
        process.kill(-child.pid, 'SIGTERM');
      } catch {
        /* already closed */
      }
    }
  }
  signal?.addEventListener('abort', cancel, { once: true });
  child.stdin.on('error', () => {
    inputFailed = true;
    cancel();
  });
  child.stdin.end(body);
  const chunks = child.stdout[Symbol.asyncIterator]();
  try {
    let head = Buffer.alloc(0);
    let end = -1;
    let headers = '';
    let status = 0;
    for (let interim = 0; ; ) {
      while (end < 0 && head.length < 16384) {
        const chunk = await chunks.next();
        if (chunk.done) break;
        head = Buffer.concat([head, chunk.value]);
        end = head.indexOf('\r\n\r\n');
      }
      signal?.throwIfAborted();
      if (end > 16384 || (end < 0 && head.length >= 16384)) throw new Error('llmproxy headers exceed 16 KiB');
      if (end < 0) {
        await checkTransport('headers');
        throw new Error(`llmproxy incomplete headers after ${Date.now() - started}ms`);
      }
      headers = head.subarray(0, end).toString('latin1');
      status = Number(/^HTTP\/1\.[01] (\d{3})/.exec(headers)?.[1]);
      // Gateways that answer Expect: 100-continue make curl dump the interim
      // 1xx head before the real one; skip it instead of rejecting it.
      if (status >= 100 && status < 200 && interim++ < 4) {
        head = head.subarray(end + 4);
        // curl can deliver the final headers and body in the same stdout read.
        end = head.indexOf('\r\n\r\n');
        continue;
      }
      break;
    }
    if (!status || status < 200 || status >= 600 || (status >= 300 && status < 400)) throw new Error('Invalid llmproxy response');
    const type = /^content-type:\s*([^\r\n]+)/im.exec(headers)?.[1] ?? 'application/json';
    async function* bytes() {
      try {
        if (head.length > end + 4) yield head.subarray(end + 4);
        for await (const chunk of chunks) yield chunk;
        await checkTransport('response stream');
      } finally {
        signal?.removeEventListener('abort', cancel);
        cancel();
      }
    }
    const stream = Readable.toWeb(Readable.from(bytes(), { objectMode: false })) as ReadableStream<Uint8Array<ArrayBuffer>>;
    if (converted && status === 200 && type.startsWith('text/event-stream')) {
      // 0.8.2 emits compact, single-line SSE JSON. Supply the metadata the
      // OpenAI SDK requires, retaining chunk boundaries for all other APIs.
      let pending = '';
      const adapted = stream
        .pipeThrough(new TextDecoderStream())
        .pipeThrough(
          new TransformStream<string, string>({
            transform(chunk, controller) {
              pending += chunk;
              let end: number;
              while ((end = pending.indexOf('\n')) >= 0) {
                let line = pending.slice(0, end);
                pending = pending.slice(end + 1);
                if (line.startsWith('data: {')) {
                  const event = JSON.parse(line.slice(6));
                  if (event.type === 'response.created') event.response.created_at ??= createdAt;
                  if (event.type === 'response.output_item.done' && event.item?.type === 'function_call') {
                    event.item.id ??= event.item.call_id;
                    event.item.status ??= 'completed';
                  }
                  line = 'data: ' + JSON.stringify(event);
                }
                controller.enqueue(line + '\n');
              }
              if (pending.length > 1048576) throw new Error('Oversized llmproxy event');
            },
            flush(controller) {
              if (pending) controller.enqueue(pending);
            },
          }),
        )
        .pipeThrough(new TextEncoderStream());
      return new Response(adapted, { status, headers: { 'content-type': type } });
    }
    return new Response(stream, { status, headers: { 'content-type': type } });
  } catch (error) {
    signal?.removeEventListener('abort', cancel);
    cancel();
    throw error;
  }
}

export default class LlmproxyExtension {
  static metadata = {
    name: 'llmproxy',
    version: '1.1.0',
    description: 'Scoped local Chat and Responses providers',
    capabilities: ['providers'],
  };

  getProviders() {
    return ['llmproxy', 'llmproxy-responses'].map((id) => ({
      id,
      name: id === 'llmproxy' ? 'llmproxy Chat' : 'llmproxy Responses',
      provider: { name: id },
      strategy: {
        isRetryable: () => false,
        async loadModels(profile: { id: string }) {
          try {
            const response = await gateway(base + '/models');
            if (!response.ok) {
              await response.body?.cancel();
              throw new Error();
            }
            const data = (await response.json()).data;
            const models = data.map((model: { id: string }) => ({
              id: model.id,
              providerId: profile.id,
              supportsTools: true,
              // Local budgeting caps, not upstream context-window claims.
              ...(nativeGpt(model.id) ? { maxInputTokens: 128000, maxOutputTokensLimit: 8192 } : {}),
            }));
            return { success: models.length > 0, models };
          } catch {
            return { success: false, models: [], error: `Check llmproxy availability and the ${process.env.LLMPROXY_AIDERDESK_ENV ?? 'llmproxy-aiderdesk'} secret-manager scope.` };
          }
        },
        createLlm(_profile: unknown, model: { id: string }) {
          const options = { baseURL: base, apiKey: 'unused', fetch: gateway };
          if (id === 'llmproxy-responses') {
            const responses = sdk('@ai-sdk/openai').createOpenAI(options).responses(model.id);
            // Stateless conversion requires full prior tool calls, not stored item references.
            for (const method of ['doStream', 'doGenerate']) {
              const original = responses[method].bind(responses);
              responses[method] = (args: any) =>
                original({
                  ...args,
                  providerOptions: {
                    ...args.providerOptions,
                    openai: {
                      ...(nativeGpt(model.id) ? { include: ['reasoning.encrypted_content'] } : {}),
                      ...args.providerOptions?.openai,
                      store: false,
                    },
                  },
                });
            }
            return responses;
          }
          return sdk('@ai-sdk/openai-compatible').createOpenAICompatible({ ...options, name: id, includeUsage: true })(model.id);
        },
      },
    }));
  }
}
