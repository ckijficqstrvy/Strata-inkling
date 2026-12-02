import os from "node:os";
import { LMStudioClient } from "@lmstudio/sdk";

const PROFILES = {
  "64k-q4": {
    contextLength: 65536,
    llamaKCacheQuantizationType: "q4_0",
    llamaVCacheQuantizationType: "q4_0",
    contextCheckpoints: 4,
    speculativeDraftMaxTokens: 3,
    speculativeDraftMinTokens: 0,
    speculativeDraftMinContinueProbability: 0,
  },
  "32k-q8": {
    contextLength: 32768,
    llamaKCacheQuantizationType: "q8_0",
    llamaVCacheQuantizationType: "q8_0",
    contextCheckpoints: 4,
    speculativeDraftMaxTokens: 3,
    speculativeDraftMinTokens: 0,
    speculativeDraftMinContinueProbability: 0,
  },
};

function parseArgs(argv) {
  const opts = {
    profile: "64k-q4",
    model: "ternary-bonsai-2.5-27b",
    threads: Math.max(2, Math.min(os.cpus().length - 1, 8)),
    ttl: undefined,
    unloadOnly: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--profile" && argv[i + 1]) opts.profile = argv[++i];
    else if (arg === "--model" && argv[i + 1]) opts.model = argv[++i];
    else if (arg === "--threads" && argv[i + 1]) opts.threads = Number(argv[++i]);
    else if (arg === "--ttl" && argv[i + 1]) opts.ttl = Number(argv[++i]);
    else if (arg === "--unload-only") opts.unloadOnly = true;
  }
  return opts;
}

const opts = parseArgs(process.argv.slice(2));
const client = new LMStudioClient();

// Unload all currently loaded LLMs to guarantee 12 GB VRAM headroom
const loaded = await client.llm.listLoaded();
for (const m of loaded) {
  await m.unload();
}

if (opts.unloadOnly) {
  console.log(JSON.stringify({ ok: true, unloaded: loaded.map((m) => m.identifier) }));
  process.exit(0);
}

const preset = PROFILES[opts.profile];
if (!preset) {
  console.error(`Unknown profile "${opts.profile}". Valid profiles: ${Object.keys(PROFILES).join(", ")}`);
  process.exit(2);
}

const loadConfig = {
  gpu: { ratio: 1 },
  contextLength: preset.contextLength,
  maxParallelPredictions: 1,
  useUnifiedKvCache: true,
  offloadKVCacheToGpu: true,
  flashAttention: true,
  contextCheckpoints: preset.contextCheckpoints,
  llamaKCacheQuantizationType: preset.llamaKCacheQuantizationType,
  llamaVCacheQuantizationType: preset.llamaVCacheQuantizationType,
  keepModelInMemory: false,
  tryMmap: true,
  speculativeDraftMtp: true,
  speculativeDraftMaxTokens: preset.speculativeDraftMaxTokens,
  speculativeDraftMinTokens: preset.speculativeDraftMinTokens,
  speculativeDraftMinContinueProbability: preset.speculativeDraftMinContinueProbability,
  llamaCppArgumentsOverride: {
    enabled: true,
    disabledParameters: ["--threads"],
    overrideParameters: [{ key: "--threads", value: String(opts.threads) }],
    excludeAllConfig: false,
  },
};

const loadOpts = {
  identifier: opts.model,
  config: loadConfig,
  verbose: false,
};
if (Number.isFinite(opts.ttl) && opts.ttl > 0) {
  loadOpts.ttl = opts.ttl;
}

const t0 = Date.now();
await client.llm.load(opts.model, loadOpts);
const elapsed = ((Date.now() - t0) / 1000).toFixed(2);

console.log(JSON.stringify({
  ok: true,
  model: opts.model,
  profile: opts.profile,
  contextLength: preset.contextLength,
  kvCache: `${preset.llamaKCacheQuantizationType}/${preset.llamaVCacheQuantizationType}`,
  parallel: 1,
  mtpMaxDraft: preset.speculativeDraftMaxTokens,
  threads: opts.threads,
  loadSeconds: Number(elapsed),
  endpoints: {
    nativeChat: "http://127.0.0.1:1234/api/v1/chat",
    openaiBase: "http://127.0.0.1:1234/v1",
  },
}, null, 2));

process.exit(0);
