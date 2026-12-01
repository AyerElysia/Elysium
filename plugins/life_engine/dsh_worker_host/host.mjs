/** Native DSH runtime for one activation. Only its scoped file tools can reach the filesystem. */
import { writeFile, readdir, rename, stat, open } from 'node:fs/promises'
import { spawn } from 'node:child_process'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { installFileTools } from './files.mjs'

process.umask(0o077)
const chunks = []
for await (const chunk of process.stdin) chunks.push(chunk)
const { run, settings, prompt, sessions, previous, python, project, inputNames } = JSON.parse(Buffer.concat(chunks))
const base = process.cwd()
const dirs = { inputs: path.join(base, 'inputs'), drafts: run.artifact_dir, ...(previous ? { previous } : {}) }
const controller = new AbortController()
let rejectStop
const stop = new Promise((_, reject) => { rejectStop = reject })
stop.catch(() => {})
let reason
function abort(message) {
  reason ??= message
  controller.abort(new Error(reason))
  rejectStop(new Error(reason))
}
process.once('SIGTERM', () => abort('cancelled'))
const timeout = setTimeout(() => abort('Worker time budget exhausted'), settings.timeout_seconds * 1000)
let ctx
let tokens = 0
let steps = 0
let lastError
let inFlightReserve = 0
const pkg = subpath => import(pathToFileURL(path.join(settings.dsh_root, subpath, 'lib/index.js')).href)
const param = description => ({ type: 'string', required: true, description })
function installTool(name, description, parameters, execute) {
  ctx.tools.register({ name, description, parameters,
    output: { schema: {type:'string'}, render: (_args, result) => [{type:'text',text:result}] },
    async execute(args, exec) { exec.signal.throwIfAborted(); return execute(args, exec.signal) },
  })
}
async function webTool(name, args, signal) {
  const child = spawn(python, ['-m', 'plugins.life_engine.dsh_worker_host.web_bridge'], {
    cwd: project, stdio: ['pipe', 'pipe', 'ignore'], signal,
    env: {PATH:process.env.PATH, LANG:'C.UTF-8', HOME:base, DEEPSEEK_WEB_API_KEY:settings.web_api_key},
  })
  const parts = []
  const result = new Promise((resolve, reject) => {
    child.stdout.on('data', data => parts.push(data))
    child.on('error', reject)
    child.on('close', code => code === 0 ? resolve(Buffer.concat(parts).toString()) : reject(Error('Web tool failed')))
    child.stdin.on('error', reject)
  })
  child.stdin.end(JSON.stringify({name,args,options:settings.web_options ?? {}}))
  const payload = JSON.parse(await result)
  if (typeof payload.success !== 'boolean') throw Error('Invalid web-tool response')
  return JSON.stringify(payload)
}
async function runActivation() {
  const { Context } = await pkg('vendor/cordis')
  ctx = new Context()
  async function mount(subpath, cfg) {
    const mod = await pkg('packages/' + subpath)
    await ctx.plugin(mod.default ?? mod, cfg)
  }
  await mount('llm/llm')
  await mount('core/session')
  await mount('session/session-projection')
  await mount('core/system-prompt', { personaPrefix: settings.system_prompt, includeHarnessIdentity:false, includeRuntimeContext:false })
  await mount('fs/fs-local')
  await mount('session/working-directory')
  await mount('core/tools')
  await mount('core/tool-executor-native')
  await mount('core/agent')
  await mount('core/agent-loop', { agents:[] })
  const route = 'elysium-worker'
  process.env.ELYSIUM_WORKER_MODEL_KEY = settings.api_key
  await mount('llm/llm-pi-ai', {providers:{[route]:{
    api:'openai-completions', baseURL:settings.base_url, apiKeyEnv:'ELYSIUM_WORKER_MODEL_KEY',
    displayName:settings.provider, models:[{id:settings.model,name:settings.model,
      contextWindow:settings.context_window,maxTokens:settings.max_output_tokens}],
  }}})
  await mount('session/session-persistence-jsonl',{root:sessions,compression:'none'})
  await mount('session-query/session-query')
  await mount('subagent/subagent')
  await mount('subagent/subagent-spawn-in-process',{providerName:'spawn'})

  installFileTools(installTool,dirs,settings,base,param)
  if (settings.access === 'web') {
    if (!settings.web_api_key) throw Error('Web credential unavailable')
    installTool('web_search','Search the public web and return cited sources.',
      {queries:{type:'array',items:{type:'string'},required:true}},(args,signal)=>webTool('web_search',args,signal))
    installTool('web_fetch','Read a public HTTP(S) page.',{url:param('Public URL')},
      (args,signal)=>webTool('web_fetch',args,signal))
  }

  ctx.on('session/event', (session,event) => {
    if (session.id !== run.child_id) return
    if (event.type === 'turn/end' && event.data.reason?.kind === 'error') lastError = event.data.reason.error?.message
    const usage = event.type === 'assistant/message' ? event.data.usage : undefined
    const total = usage?.totalTokens ?? (usage ? usage.inputTokens + usage.outputTokens : undefined)
    if (inFlightReserve && Number.isSafeInteger(total) && total > 0) {
      tokens += total-inFlightReserve
      inFlightReserve = 0
    }
  })
  ctx.on('llm/stream', (opts, next) => {
    // Cold continuation may notify the inert DSH owner. Only Elysium's heartbeat has a thinking parent.
    if (opts.sessionId !== run.child_id) throw Error('Worker owner has no inference route')
    controller.signal.throwIfAborted()
    const inputReserve = Buffer.byteLength(JSON.stringify([opts.messages,opts.tools ?? []]))
    const balance = settings.max_total_tokens - tokens
    if (steps >= settings.max_turns) throw Error('Worker turn budget exhausted')
    const maxOutput = opts.maxTokens ?? settings.max_output_tokens
    if (settings.context_window < inputReserve + maxOutput) throw Error('Worker model context budget exhausted')
    if (balance < inputReserve + maxOutput) throw Error('Worker token budget exhausted')
    steps++
    // Reserve the full conservative input and output estimate if the upstream omits usage.
    inFlightReserve = inputReserve + maxOutput
    tokens += inFlightReserve
    return next()
  })
  const routeOptions = { provider:route, model:settings.model, maxTokens:settings.max_output_tokens }
  const parent = previous
    ? (await ctx.agentLoop.resume(ctx,{resumeSessionId:run.owner_id,agentOptions:routeOptions})).agent
    : await ctx.agentLoop.create(run.owner_id,routeOptions,{cwd:base})
  const priorFiles = previous ? (await readdir(previous,{recursive:true})).filter(file=>!file.includes('\0')) : []
  const task = [{type:'text',text:prompt + '\n\n' + JSON.stringify({inputs:inputNames.map(p=>'inputs/'+p),
    previous:priorFiles.map(p=>'previous/'+p),output:'drafts/'})}]
  if (!previous) {
    const active = await ctx.subagents.startActivation({provider:'spawn',childId:run.child_id,
      label:'Elysium worker',prompt:task,parent,signal:controller.signal,delivery:'caller'})
    return active.result
  }
  const ending = new Promise(resolve => {
    ctx.on('subagent/end', info => {
      if (info.id === run.child_id) resolve({stopReason:info.stopReason, output:info.lastAssistantMessage})
    })
  })
  await ctx.subagents.sendMessage(parent,run.child_id,task,{signal:controller.signal})
  return ending
}

async function closeResult() {
  try {
    const result = await Promise.race([runActivation(),stop])
    const output = (result.output ?? []).filter(p=>p.type==='text').map(p=>p.text).join('\n')
    if (result.stopReason !== 'completed') throw Error(reason ?? lastError ?? result.diagnostic ?? ('DSH ended: '+result.stopReason))
    const draftEntries = await readdir(run.artifact_dir,{recursive:true,withFileTypes:true})
    const draftCount = draftEntries.filter(entry=>entry.isFile()).length
    if (!output.trim() && draftCount===0) throw Error('DSH completed without a visible report or draft')
    await writeFile(run.summary_path,output,{mode:0o600,flush:true})
    const buf = Buffer.from(output)
    let end = Math.min(2048,buf.length)
    while(end < buf.length && (buf[end] & 0xc0) === 0x80) end--
    return {state:'completed',summary:buf.subarray(0,end).toString(),summary_truncated:end < buf.length,draft_count:draftCount}
  } catch(error) {
    if (!reason) {
      const detail = String(error?.message ?? error).split('\n')[0].slice(0,350)
      reason = [settings.api_key,settings.web_api_key].filter(Boolean).reduce((s,key)=>s.replaceAll(key,'[redacted]'),detail)
    }
    return {state:reason === 'cancelled'?'cancelled':'failed',error:reason}
  }
}
const outcome = await closeResult()
clearTimeout(timeout)
if (ctx) {
  // Terminal state is published only after DSH has flushed and released Session ownership.
  try { await ctx.fiber.dispose() } catch { outcome.state='failed'; outcome.error='DSH session flush failed' }
}
try { await stat(path.join(base,'cancel')); outcome.state='cancelled'; outcome.error='cancelled' } catch {}
await writeFile(path.join(base,'.terminal'),JSON.stringify({...run,...outcome,steps,token_budget_reserved:tokens}),{mode:0o600,flush:true})
await rename(path.join(base,'.terminal'),path.join(base,'status.json'))
const receiptDirectory = await open(base,'r')
try { await receiptDirectory.sync() } finally { await receiptDirectory.close() }
