// Opt-in direct provider smoke; makes real requests. No AiderDesk tasks or settings modified.
import { createRequire } from 'node:module';
import { homedir } from 'node:os';
import { fileURLToPath } from 'node:url';
const req = createRequire(homedir() + '/code/aider-desk/package.json');
const file = fileURLToPath(new URL('aiderdesk.ts', import.meta.url));
const ext = await req('jiti').createJiti(file).import(file);
const { streamText, tool, jsonSchema, stepCountIs } = req('ai');
const providers = new ext.default().getProviders();
const selection = process.argv[2];
if (!providers.some((p) => p.id === selection)) throw new Error('Specify llmproxy or llmproxy-responses');
const p = providers.find((p) => p.id === selection);
const chat = p.id === 'llmproxy';
const model = p.strategy.createLlm(p, { id: process.env.LLMPROXY_SMOKE_MODEL || (chat ? 'qwen3.6-flash' : 'qwen3.8-flash') });
let errors = [],
  deltas = 0,
  reasoning = 0,
  calls = 0,
  text = '';
const tools = chat || process.argv.includes('--tool');
const opts = tools
  ? {
      tools: {
        gateway_ping: tool({
          description: 'Return a fixed ping reply',
          inputSchema: jsonSchema({ type: 'object', properties: {}, required: [] }),
          execute: async () => {
            calls++;
            return 'LLM_GATEWAY_OK';
          },
        }),
      },
      stopWhen: stepCountIs(2),
    }
  : {};
const s = streamText({
  model,
  ...opts,
  system: tools
    ? 'Call gateway_ping exactly once, then return its exact output without formatting.'
    : 'Output only the requested literal.',
  prompt: tools ? 'Use gateway_ping to get the test result.' : 'Reply exactly LLM_GATEWAY_OK',
  maxRetries: 0,
  maxOutputTokens: 1024,
  abortSignal: AbortSignal.timeout(40000),
  onError: () => {},
});
for await (const x of s.fullStream) {
  if (x.type === 'error') errors.push([x.error.name, x.error.statusCode, x.error.value?.type]);
  if (x.type === 'reasoning-delta') reasoning++;
  if (x.type === 'text-delta') {
    text += x.text;
    deltas++;
  }
}
const exact = text.trim() === 'LLM_GATEWAY_OK';
console.log(p.id, { calls, exact, deltas, reasoning, errors: errors.slice(0, 3) });
if (!exact || !deltas || errors.length || calls !== Number(tools)) process.exitCode = 1;
