/** Pi tools for the discrete CLI verifier and true-logprob HTTP verifier. */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const MAX_EXEC_TIMEOUT_MS = 30 * 60 * 1000;
const MAX_REPORT_CHARS = 60000;
const MAX_TRACKERS = 8;
const MAX_TRACKER_STEPS = 200;
const trackers = new Map<string, { task: string; steps: unknown[]; images: unknown[]; scores: number[]; reps: unknown[]; nEvaluations: number }>();
let trackerSeq = 0;
function runnerPath() { return process.env.PI_LLM_VERIFIER_BIN || join(dirname(fileURLToPath(import.meta.url)), "..", "bin", "pi-llm-verifier.py"); }
function clip(s: string) { return s.length <= MAX_REPORT_CHARS ? s : s.slice(0, MAX_REPORT_CHARS) + "\n…[truncated]"; }
function schemaTrajectory() { return { anyOf: [{type:"string"}, {type:"array", items:{type:"object"}}] }; }
function commonOptions() { return { type:"object", properties: { timeoutSeconds:{type:"number"}, attempts:{type:"number"}, maxCandidates:{type:"number"}, model:{type:"string"}, endpoint:{type:"string"}, httpTimeout:{type:"number"}, nEvaluations:{type:"number"}, cache:{type:"string"}, seed:{type:"number"}, pivots:{type:"number"}, allowUrlImages:{type:"boolean"}, lenientScores:{type:"boolean"}, checkInput:{type:"boolean"} } }; }
async function invoke(pi: ExtensionAPI, params: any, mode: string, operation?: string, signal?: AbortSignal, onUpdate?: any) {
  const dir = await mkdtemp(join(tmpdir(), "pi-llm-verifier-ext-"));
  try {
    const input = join(dir, "input.json"); const {options: optionPayload, ...payload} = params; await writeFile(input, JSON.stringify(payload), {mode:0o600});
    const flags: string[] = mode === "llm-verifier" ? ["--mode", mode, "--operation", operation || "select"] : [];
    const o=optionPayload || {};
    for (const [key,flag] of [["timeoutSeconds","--timeout"],["attempts","--attempts"],["maxCandidates","--max-candidates"],["model","--model"],["endpoint","--endpoint"],["httpTimeout","--http-timeout"],["nEvaluations","--n-evaluations"],["cache","--cache"],["seed","--seed"],["pivots","--pivots"]] as const) if (o[key] !== undefined) flags.push(flag, String(Math.trunc(o[key])));
    if (o.lenientScores) flags.push("--lenient-scores"); if (o.allowUrlImages) flags.push("--allow-url-images"); if (o.checkInput) flags.push("--check-input");
    const result = await pi.exec(process.env.PI_LLM_VERIFIER_PYTHON || "python3", [runnerPath(), "--input", input, ...flags], {signal, timeout:MAX_EXEC_TIMEOUT_MS});
    let report: any; try { report=JSON.parse(result.stdout || ""); } catch { throw new Error(`verifier output was not JSON (exit ${result.code})`); }
    if (result.code !== 0 && result.code !== 3) throw new Error(`verifier exited ${result.code}: ${(result.stderr || "").slice(0,400)}`);
    if (report.status !== "SELECTED" && report.status !== "OK" && report.status !== "BLOCKED" && report.status !== "INPUT_OK") throw new Error("unknown verifier status");
    return report;
  } finally { await rm(dir,{recursive:true,force:true}).catch(()=>{}); }
}
function tool(name:string,label:string,description:string,parameters:any,execute:any) { return {name,label,description,promptSnippet:description,parameters,execute}; }

export default function extension(pi: ExtensionAPI): void {
  pi.registerTool(tool("llm_verify_candidates","LLM verify candidates","Run the read-only pi-discrete-judge GLM+Agy+Luna tournament.",{
    type:"object",properties:{task:{type:"string"},criteria:{type:"array",items:{type:"string"}},candidates:{type:"array",items:{type:"object",properties:{id:{type:"string"},label:{type:"string"},trajectory:schemaTrajectory(),steps:{type:"array"}},required:["id"]}},options:commonOptions()},required:["task","candidates"]
  },async (_id:any,p:any,s:any,u:any)=>{ const report=await invoke(pi,p,"pi-discrete-judge",undefined,s,u); return {content:[{type:"text",text:clip(JSON.stringify(report,null,2))}],details:{report}}; }));

  pi.registerTool(tool("llm_compare_candidates","LLM compare candidates","Compare two trajectories using true token-level logprob scoring; missing endpoint returns BLOCKED.",{
    type:"object",properties:{task:{type:"string"},criteria:{},candidate_a:{type:"object"},candidate_b:{type:"object"},images:{type:"array"},ground_truth_note:{type:"string"},options:commonOptions()},required:["task","criteria","candidate_a","candidate_b"]
  },async (_id:any,p:any,s:any,u:any)=>{ const report=await invoke(pi,p,"llm-verifier","compare",s,u); return {content:[{type:"text",text:clip(JSON.stringify(report,null,2))}],details:{report}}; }));

  pi.registerTool(tool("llm_track_progress","LLM track progress","Score selected finished-trajectory checkpoints in true logprob mode.",{
    type:"object",properties:{task:{type:"string"},steps:{type:"array"},checkpoint_steps:{type:"array",items:{type:"number"}},images:{type:"array"},options:commonOptions()},required:["task","steps"]
  },async (_id:any,p:any,s:any,u:any)=>{ const report=await invoke(pi,p,"llm-verifier","track",s,u); return {content:[{type:"text",text:clip(JSON.stringify(report,null,2))}],details:{report}}; }));

  pi.registerTool(tool("llm_progress_tracker","LLM online progress tracker","Create/update/result/drop a bounded prefix-only true-logprob progress tracker.",{
    type:"object",properties:{operation:{type:"string",enum:["create","update","result","drop"]},trackerId:{type:"string"},task:{type:"string"},step:{},images:{type:"array"},nEvaluations:{type:"number"},options:commonOptions()},required:["operation"]
  },async (_id:any,p:any,s:any,u:any)=>{
    const op=p.operation;
    if(op === "create") { if(trackers.size>=MAX_TRACKERS) return {content:[{type:"text",text:JSON.stringify({status:"BLOCKED",block_reason:"tracker_limit"})}]}; const id=`pt-${++trackerSeq}`; trackers.set(id,{task:String(p.task||""),steps:[],images:p.images||[],scores:[],reps:[],nEvaluations:Math.max(1,Math.min(8,Math.trunc(p.nEvaluations||1)))}); return {content:[{type:"text",text:JSON.stringify({status:"OK",trackerId:id})}],details:{trackerId:id}}; }
    const id=p.trackerId; const t=id ? trackers.get(id) : undefined;
    if(!t) return {content:[{type:"text",text:JSON.stringify({status:"ERROR",error:"unknown tracker id"})}]};
    if(op === "drop") { trackers.delete(id); return {content:[{type:"text",text:JSON.stringify({status:"OK",dropped:id})}]}; }
    if(op === "result") { const report={status:"OK",mode:"llm-verifier",steps:t.steps.map((_,i)=>i+1),scores:t.scores,final:t.scores[t.scores.length-1] ?? null,per_rep_scores:t.reps}; return {content:[{type:"text",text:clip(JSON.stringify(report,null,2))}],details:{report}}; }
    if(op !== "update" || t.steps.length>=MAX_TRACKER_STEPS) return {content:[{type:"text",text:JSON.stringify({status:"BLOCKED",block_reason:"tracker_history_bound"})}]};
    t.steps.push(p.step); if(Array.isArray(p.images)) t.images.push(...p.images);
    const payload={task:t.task,steps:t.steps,images:t.images,n_evaluations:t.nEvaluations}; const report=await invoke(pi,payload,"llm-verifier","track",s,u);
    if(report.status === "OK") { t.scores.push(report.final); t.reps.push(report.per_rep_scores); }
    return {content:[{type:"text",text:clip(JSON.stringify(report,null,2))}],details:{report,trackerId:id}};
  }));
}
