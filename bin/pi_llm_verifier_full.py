"""Dependency-light true-logprob verifier implementation.

This module intentionally has no provider SDK dependency.  It implements the
reusable pieces of llm-as-a-verifier over an OpenAI-compatible HTTP endpoint.
"""
from __future__ import annotations
import base64, json, math, os, random, re, string, threading
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

MODE = "llm-verifier"
GRANULARITY = 20
SCORE_VALUES = {chr(65+i): float(20-i) for i in range(20)}
SCALE = {"score_format":"LETTER_A_TO_T", "valid_tokens": SCORE_VALUES,
         "scale_description":"A is highest success and T is lowest success."}
SCORE_VALUES.update({k.lower(): v for k,v in list(SCORE_VALUES.items())})
PROGRESS_VALUES = {chr(65+i): i/19 for i in range(20)}
PROGRESS_VALUES.update({k.lower(): v for k,v in list(PROGRESS_VALUES.items())})
MAX_RESPONSE_BYTES = 4_000_000
MAX_IMAGE_BYTES = 4_000_000
MAX_IMAGES = 16
MAX_WORKERS = 32
MAX_REPEATS = 8
MAX_STEPS = 200
MAX_CRITERIA = 12
MAX_TEXT = 48_000

class FullVerifierError(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(detail); self.block_reason=reason; self.detail=detail
class ScoreEvidenceError(FullVerifierError):
    def __init__(self, detail): super().__init__("missing_score_evidence", detail)
class ImageError(FullVerifierError):
    def __init__(self, detail): super().__init__("image_rejected", detail)
class CallError(FullVerifierError):
    def __init__(self, detail): super().__init__("verifier_call_failed", detail)

# ---------- score extraction ----------
def _tag_lps(tokens, positions, tag):
    if not tokens or not positions: return None
    for suffix in (tag, tag[:-1]):
        found=None; joined=""
        for i,t in enumerate(tokens):
            joined += str(t)
            if joined.rstrip().endswith(suffix) and i+1 < len(positions): found=positions[i+1]
        if found is not None: return found
    return None

find_tag_logprobs = _tag_lps

def _norm_score(v): return (v-1.0)/19.0

def score_evidence(text, tokens=None, position_logprobs=None, tag="<score_A>"):
    alts = _tag_lps(tokens, position_logprobs, tag)
    vals={}
    if alts:
        for tok, lp in alts:
            try: lp=float(lp)
            except (TypeError,ValueError): continue
            t=str(tok or "").strip()
            if t.startswith(">"): t=t[1:].strip()
            if t in SCORE_VALUES:
                v=SCORE_VALUES[t]; vals[v]=max(vals.get(v,-math.inf),lp)
        if vals:
            mx=max(vals.values()); probs={v:math.exp(lp-mx) for v,lp in vals.items()}; total=sum(probs.values())
            return _norm_score(sum(v*p for v,p in probs.items())/total), "logprob"
    name=re.escape(tag.strip("<>"))
    matches=list(re.finditer(rf"<{name}>\s*([A-Ta-t])\s*</{name}>", text or "", re.I))
    if matches:
        letter=matches[-1].group(1)
        return _norm_score(SCORE_VALUES[letter]), "text_fallback"
    return None, "missing"

def extract_score(text, tokens=None, position_logprobs=None, tag="<score_A>", *, strict=False):
    score, source=score_evidence(text,tokens,position_logprobs,tag)
    if score is None and strict: raise ScoreEvidenceError(f"no valid evidence for {tag}")
    return 0.5 if score is None else score

def _progress_expected(alts):
    vals={}
    for tok,lp in alts or []:
        t=str(tok or "").lstrip().lstrip(">").lstrip()
        if t and t[0] in PROGRESS_VALUES:
            v=PROGRESS_VALUES[t[0]]; vals[v]=max(vals.get(v,-math.inf),float(lp))
    if not vals: return None
    mx=max(vals.values()); p={v:math.exp(lp-mx) for v,lp in vals.items()}; total=sum(p.values())
    return sum(v*x/total for v,x in p.items())

def extract_progress_scores(text,tokens,positions,n,*,strict=False):
    out=[None]*n; joined=""; ends=[]
    for i,t in enumerate(tokens or []): joined+=str(t); ends.append((len(joined),i+1))
    for k in range(1,n+1):
        idx=joined.find(f"<c{k}>")
        if idx>=0:
            target=idx+len(f"<c{k}>")
            for end,nextpos in ends:
                if end>target and nextpos-1 < len(positions or []):
                    out[k-1]=_progress_expected(positions[nextpos-1]); break
        if out[k-1] is None:
            m=re.search(rf"<c{k}>\s*([A-Ta-t])\s*</c{k}>",text or "",re.I)
            if m: out[k-1]=PROGRESS_VALUES[m.group(1)]
    if any(x is None for x in out):
        bare=[x.strip() for x in (text or "").splitlines() if len(x.strip())==1 and x.strip() in PROGRESS_VALUES]
        if len(bare)==n:
            out=[PROGRESS_VALUES[x] if v is None else v for x,v in zip(bare,out)]
    if strict and any(x is None for x in out): raise ScoreEvidenceError("missing progress score evidence")
    return out

# ---------- usage ----------
def _num(x): return int(x) if isinstance(x,(int,float)) and x>=0 else 0
class TokenUsage:
    def __init__(self): self._lock=threading.Lock(); self.reset()
    def reset(self):
        with getattr(self,"_lock",threading.Lock()): self.requests=0; self.calls=0; self.input_tokens=0; self.cached_input_tokens=0; self.output_tokens=0; self.reasoning_tokens=0
    def record(self, usage):
        with self._lock:
            self.requests += 1
            if not isinstance(usage,dict): return
            self.calls += 1; self.input_tokens += _num(usage.get("prompt_tokens")); self.output_tokens += _num(usage.get("completion_tokens"))
            pd=usage.get("prompt_tokens_details") or {}; cd=usage.get("completion_tokens_details") or {}
            self.cached_input_tokens += _num(pd.get("cached_tokens",usage.get("prompt_cache_hit_tokens",0))); self.reasoning_tokens += _num(cd.get("reasoning_tokens"))
    def snapshot(self):
        with self._lock:
            return {"requests":self.requests,"calls":self.calls,"input_tokens":self.input_tokens,"cached_input_tokens":self.cached_input_tokens,"uncached_input_tokens":max(0,self.input_tokens-self.cached_input_tokens),"output_tokens":self.output_tokens,"reasoning_tokens":self.reasoning_tokens,"cache_hit_rate":self.cached_input_tokens/self.input_tokens if self.input_tokens else 0.0,"usage_reported":self.calls>0}

def usage_from_response(response):
    return response.get("usage") if isinstance(response,dict) else None

# ---------- images ----------
def as_image_list(images):
    if images is None:return []
    if isinstance(images,(str,bytes,os.PathLike,dict)):return [images]
    return list(images)
def sniff_mime(data: bytes):
    if data[:8]==b"\x89PNG\r\n\x1a\n": return "image/png"
    if data[:3]==b"\xff\xd8\xff": return "image/jpeg"
    if data[:6] in (b"GIF87a",b"GIF89a"): return "image/gif"
    if data[:4]==b"RIFF" and data[8:12]==b"WEBP": return "image/webp"
    raise ImageError("unsupported image magic type")
def _bounded(data):
    if len(data)>MAX_IMAGE_BYTES: raise ImageError("image exceeds size bound")
    if not data: raise ImageError("empty image")
    return data
def load_image(ref, *, allow_url=False, max_bytes=MAX_IMAGE_BYTES):
    if isinstance(ref,bytes): data=ref
    elif isinstance(ref,(list,tuple)):
        if len(ref)>max_bytes or any(not isinstance(x,int) or not 0<=x<=255 for x in ref): raise ImageError("invalid byte image")
        data=bytes(ref)
    elif isinstance(ref,dict):
        raw=ref.get("base64")
        if not isinstance(raw,str): raise ImageError("image object requires base64")
        try:data=base64.b64decode(raw,validate=True)
        except Exception as e:raise ImageError(f"invalid base64 image: {e}")
    elif isinstance(ref,(str,os.PathLike)):
        s=os.fspath(ref)
        if s.startswith("data:"):
            try:data=base64.b64decode(s.split(",",1)[1],validate=True)
            except Exception as e:raise ImageError(f"invalid data image: {e}")
        elif s.startswith(("http://","https://")):
            if not allow_url: raise ImageError("URL images require explicit opt-in")
            try:
                with urlopen(s,timeout=15) as r: data=r.read(max_bytes+1)
            except Exception as e: raise ImageError(f"URL image fetch failed: {type(e).__name__}")
        elif os.path.isfile(s):
            try:
                if os.path.getsize(s)>max_bytes: raise ImageError("image exceeds size bound")
                with open(s,"rb") as f:data=f.read(max_bytes+1)
            except ImageError: raise
            except OSError as e: raise ImageError(f"image read failed: {e}")
        else:
            try:data=base64.b64decode(s,validate=True)
            except Exception: raise ImageError("unsupported image reference")
    else: raise ImageError(f"unsupported image type {type(ref).__name__}")
    data=_bounded(data)
    return {"data":data,"mime":sniff_mime(data)}
def load_images(images, *, allow_url=False):
    imgs=as_image_list(images)
    if len(imgs)>MAX_IMAGES: raise ImageError("too many images")
    out=[load_image(x,allow_url=allow_url) for x in imgs]
    if sum(len(x["data"]) for x in out)>MAX_IMAGE_BYTES*2: raise ImageError("total image bytes exceed bound")
    return out

def image_parts(prompt, images):
    parts=[{"type":"text","text":prompt}]
    for im in images or []: parts.append({"type":"image_url","image_url":{"url":"data:%s;base64,%s"%(im["mime"],base64.b64encode(im["data"]).decode("ascii"))}})
    return parts

# ---------- structured evidence ----------
def _text(v,where,limit):
    if v is None:return ""
    if not isinstance(v,str):raise ValueError(f"{where} must be string")
    if len(v)>limit:raise ValueError(f"{where} exceeds bound")
    return v
def format_structured_step(step,index=1,image_offset=0):
    if not isinstance(step,dict): raise ValueError("step must be object")
    allowed={"step","action","command","stdout","stderr","files_changed","images"}
    extra=set(step)-allowed
    if extra: raise ValueError(f"step unknown keys: {sorted(extra)}")
    n=step.get("step",index)
    if isinstance(n,bool) or not isinstance(n,int) or n<1 or n>MAX_STEPS: raise ValueError("step number out of bounds")
    lines=[f"=== Agent Step {n} ==="]
    action=_text(step.get("action"),"action",2000); command=_text(step.get("command"),"command",2000)
    if action:lines.append("Action (agent narration):\n"+action)
    if command:lines.append("Command:\n"+command)
    for key,label in (("stdout","Observed output (stdout)"),("stderr","Observed output (stderr)")):
        if key in step:
            val=_text(step.get(key),key,8000); lines.append(label+":\n"+(val or "(empty)"))
    files=step.get("files_changed",[])
    if not isinstance(files,list) or len(files)>32 or any(not isinstance(x,str) or len(x)>400 for x in files): raise ValueError("files_changed out of bounds")
    if files: lines.append("Files changed:\n"+"\n".join("- "+x for x in files))
    images=step.get("images",[])
    if not isinstance(images,list) or len(images)>8: raise ValueError("step images out of bounds")
    if images: lines.append("Images: "+" ".join(f"[Image {image_offset+i+1} attached]" for i in range(len(images))))
    return "\n".join(lines), images
def normalize_steps(steps):
    if not isinstance(steps,list) or not steps or len(steps)>MAX_STEPS: raise ValueError("steps must be a bounded non-empty array")
    texts=[]; images=[]
    for i,step in enumerate(steps,1):
        if isinstance(step,str):
            if len(step)>8000: raise ValueError("step exceeds bound")
            texts.append(f"=== Agent Step {i} ===\n{step}")
        else:
            text,refs=format_structured_step(step,i,len(images)); texts.append(text); images.extend(refs)
    out="\n\n".join(texts)
    if len(out)>MAX_TEXT: raise ValueError("formatted trajectory exceeds bound")
    return out,images

def normalize_trajectory(value):
    if isinstance(value,str):
        if not value or len(value)>MAX_TEXT: raise ValueError("trajectory out of bounds")
        return value,[]
    return normalize_steps(value)

# ---------- criteria ----------
def _slug(s): return (re.sub(r"[^a-z0-9]+","_",s.lower()).strip("_")[:40] or "criterion")
def _dedup(cid,seen):
    base=cid or "criterion"; out=base; i=1
    while out in seen:i+=1;out=f"{base}_{i}"
    seen.add(out);return out
_COMMENT=re.compile(r"<!--.*?-->",re.S)
def load_criteria_file(path):
    p=str(path); candidates=[]
    if os.path.isfile(p): candidates=[p]
    else:
        name=os.path.basename(p); name=name if name.endswith(".md") else name+".md"
        candidates=[os.path.join(os.path.dirname(os.path.dirname(__file__)),"criteria",name),os.path.join(os.getcwd(),"criteria",name)]
    real=next((x for x in candidates if os.path.isfile(x)),None)
    if not real: raise ValueError(f"criteria {path!r} not found")
    text=_COMMENT.sub("",open(real,encoding="utf-8").read()); section=None; note=""; crit=[]; current=None; buf=[]; seen=set()
    def flush():
        nonlocal note,current,buf
        body="\n".join(buf).strip()
        if section=="ground_truth" and not note:note=body
        elif current is not None:current["description"]=body;crit.append(current);current=None
        buf=[]
    for line in text.splitlines():
        if line.startswith("## ") and not line.startswith("### "):
            flush(); h=line[3:].strip().lower(); section="ground_truth" if "ground truth" in h else "criteria" if "criteri" in h else None
        elif line.startswith("### ") and section=="criteria":
            flush(); h=line[4:].strip(); m=re.match(r"^(.*?)\s*\{#([A-Za-z0-9_-]+)\}\s*$",h); name=(m.group(1).strip() if m else h); cid=(m.group(2) if m else _slug(name)); current={"id":_dedup(cid,seen),"name":name}
        elif not line.startswith("# "):buf.append(line)
    flush()
    if not crit:raise ValueError(f"no criteria found in {path!r}")
    if any(not c.get("description") for c in crit):raise ValueError("criteria have empty instructions")
    return note,crit
def normalize_criteria(criteria):
    if isinstance(criteria,dict): criteria=[{"name":k,"description":v} for k,v in criteria.items()]
    if isinstance(criteria,str): return load_criteria_file(criteria)
    if not isinstance(criteria,(list,tuple)) or not criteria:raise ValueError("criteria is empty")
    out=[];seen=set()
    for i,x in enumerate(criteria):
        if isinstance(x,str):name=desc=x;cid=""
        elif isinstance(x,dict):name=str(x.get("name") or "");desc=str(x.get("description") or "");cid=str(x.get("id") or "")
        else:raise ValueError(f"criteria[{i}] invalid")
        if not desc:raise ValueError(f"criteria[{i}] missing description")
        name=name or cid or _slug(desc);out.append({"id":_dedup(cid or _slug(name),seen),"name":name,"description":desc[:4000]})
    if len(out)>MAX_CRITERIA:raise ValueError("too many criteria")
    return "",out
def resolve_criteria(criteria, ground_truth_note=None):
    note,cs=normalize_criteria(criteria)
    return (note if ground_truth_note is None else str(ground_truth_note)),cs
load_prompts = load_criteria_file

# ---------- HTTP ----------
@dataclass
class HttpConfig:
    endpoint:str; api_key:str|None; model:str; timeout:float=120; headers:dict[str,str]=field(default_factory=dict)
def http_config(endpoint=None,api_key=None,model=None,timeout=None,headers=None):
    endpoint=endpoint or os.getenv("PI_VERIFIER_LLM_ENDPOINT") or os.getenv("OPENAI_BASE_URL")
    if not endpoint: raise FullVerifierError("llm_verifier_not_configured","OpenAI-compatible endpoint is not configured")
    api_key=api_key if api_key is not None else os.getenv("PI_VERIFIER_LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    model=model or os.getenv("PI_VERIFIER_LLM_MODEL") or "gpt-4o-mini"
    timeout=float(timeout if timeout is not None else os.getenv("PI_VERIFIER_LLM_TIMEOUT",120));timeout=max(1,min(timeout,600))
    extra=headers
    if extra is None and os.getenv("PI_VERIFIER_LLM_HEADERS"):
        try:extra=json.loads(os.environ["PI_VERIFIER_LLM_HEADERS"])
        except Exception as e:raise FullVerifierError("input_invalid",f"invalid headers JSON: {e}")
    if not isinstance(extra or {},dict):raise FullVerifierError("input_invalid","headers must be an object")
    return HttpConfig(str(endpoint),api_key,str(model),timeout,{str(k):str(v) for k,v in (extra or {}).items()})
@dataclass
class ChatResult:
    text:str; tokens:list[str]|None; positions:list[list[tuple[str,float]]]|None; usage:dict|None

def chat_completion(cfg,prompt,images=None,*,top_logprobs=20,max_tokens=4096,temperature=1.0):
    endpoint=cfg.endpoint.rstrip("/"); endpoint=endpoint if endpoint.endswith("/chat/completions") else endpoint+"/chat/completions"
    content=image_parts(prompt,images) if images else prompt
    body={"model":cfg.model,"messages":[{"role":"user","content":content}],"max_tokens":max_tokens,"temperature":temperature,"logprobs":True,"top_logprobs":20}
    data=json.dumps(body,ensure_ascii=False).encode()
    req=Request(endpoint,data=data,method="POST"); req.add_header("Content-Type","application/json");req.add_header("Accept","application/json")
    if cfg.api_key:req.add_header("Authorization","Bearer "+cfg.api_key)
    for k,v in cfg.headers.items():req.add_header(k,v)
    try:
        with urlopen(req,timeout=cfg.timeout) as response:
            raw=response.read(MAX_RESPONSE_BYTES+1)
    except HTTPError as e: raise CallError(f"HTTP verifier error {e.code}")
    except (URLError,TimeoutError,OSError) as e: raise CallError(f"HTTP verifier transport error: {type(e).__name__}")
    if len(raw)>MAX_RESPONSE_BYTES:raise CallError("verifier response exceeds size bound")
    try: payload=json.loads(raw.decode("utf-8"))
    except Exception as e:raise CallError(f"invalid verifier JSON: {e}")
    try: choice=payload["choices"][0]; text=choice.get("message",{}).get("content") or ""
    except Exception as e:raise CallError(f"invalid verifier response schema: {e}")
    tokens=None;positions=None; contentlp=(choice.get("logprobs") or {}).get("content")
    if isinstance(contentlp,list):
        tokens=[];positions=[]
        for pos in contentlp:
            if not isinstance(pos,dict):continue
            tokens.append(str(pos.get("token","")));alts=[]
            for alt in pos.get("top_logprobs") or []:
                if isinstance(alt,dict) and isinstance(alt.get("token"),str):
                    try:alts.append((alt["token"],float(alt.get("logprob",-100))))
                    except (TypeError,ValueError):pass
            if not alts and isinstance(pos.get("token"),str):
                try:alts=[(pos["token"],float(pos.get("logprob",-100)))]
                except (TypeError,ValueError):pass
            positions.append(alts)
    return ChatResult(text,tokens,positions,payload.get("usage") if isinstance(payload.get("usage"),dict) else None)

class Backend:
    def __init__(self,cfg,usage=None,audit=None):self.cfg=cfg;self.usage=usage or TokenUsage();self.audit=audit;self.requests=0
    def score(self,prompt,images=None,stage="score"):
        self.requests+=1; result=chat_completion(self.cfg,prompt,images)
        self.usage.record(result.usage)
        if self.audit:self.audit(stage,prompt,result.text)
        return result

# ---------- prompts ----------
SCALE_DESCRIPTION="A is complete success (best), T is complete failure (worst) on a 20-level A-T scale."
def build_pair_prompt(problem,trace_a,trace_b,criterion,ground_truth_note="",n_images=0):
    return ("You are a strict evaluator. Judge two trajectories on ONE criterion.\n\n"+str(ground_truth_note)+"\n\n**Task:**\n"+problem+"\n\n"+(f"**Attached images:** {n_images} image(s), in order.\n\n" if n_images else "")+"**Trajectory A:**\n"+trace_a+"\n\n**Trajectory B:**\n"+trace_b+"\n\n**Rating scale:**\n"+SCALE_DESCRIPTION+"\n\n**Criterion — "+criterion["name"]+":\n"+criterion["description"]+"\n\nReason first, then end with exactly:\n<score_A> LETTER_A_TO_T </score_A>\n<score_B> LETTER_A_TO_T </score_B>")
def format_steps(steps):return normalize_steps(steps)[0]
def build_progress_prompt(problem,trajectory_text,n_steps,checkpoint_steps,n_images=0):
    lines=["You are a strict evaluator of current agent progress.","","**Task:**",problem,"",f"**Trajectory ({n_steps} steps):**",trajectory_text,"", "A means no progress and T means complete progress.","Score each checkpoint independently."]
    if n_images:lines += [f"Attached images: {n_images} (markers refer to them)."]
    for i,k in enumerate(checkpoint_steps,1):lines.append(f"Checkpoint {i} = state after step {k}")
    lines += ["", "Output exactly these tags:"]+[f"<c{i}>LETTER</c{i}>" for i in range(1,len(checkpoint_steps)+1)]
    return "\n".join(lines)

# ---------- PPT/cache ----------
def ring_cycle(n,rng):
    p=list(range(n));rng.shuffle(p);return [(p[i],p[(i+1)%n]) for i in range(n)] if n>1 else []
def bradley_terry(ra,rb):
    try:return 1/(1+math.exp(-(ra-rb)))
    except OverflowError:return 0.0 if ra<rb else 1.0
def accumulate(pairs,score,w,c):
    for a,b in pairs:
        ra,rb=score(a,b);p=bradley_terry(ra,rb);w[a]+=p;c[a]+=1;w[b]+=1-p;c[b]+=1
def select_pivots(w,c,k):return sorted(range(len(w)),key=lambda i:(-(w[i]/c[i] if c[i] else 0),i))[:min(k,len(w))]
def pivot_round_pairs(n,pivots):
    ps=set(pivots);return [(i,p) for i in range(n) if i not in ps for p in pivots]+[(a,b) for j,a in enumerate(sorted(pivots)) for b in sorted(pivots)[j+1:]]
def expected_pair_count(n,k):return n+k*(n-k)+k*(k-1)//2
def cache_key(criterion_id,task_name,a,b,rep):return f"{criterion_id}|{task_name}|{a},{b}|{rep}"
class ScoreCache:
    def __init__(self,path=None):self.path=path;self.data={};self.hits=0;self.writes=0
    def load(self):
        if self.path and os.path.isfile(self.path):
            try:
                x=json.load(open(self.path,encoding="utf-8"));self.data=x if isinstance(x,dict) else {}
            except Exception: self.data={}
        return self
    def save(self):
        if not self.path:return
        os.makedirs(os.path.dirname(os.path.abspath(self.path)),exist_ok=True);tmp=self.path+".tmp"
        with open(tmp,"w",encoding="utf-8") as f:json.dump(self.data,f,separators=(",",":"))
        os.chmod(tmp,0o600);os.replace(tmp,self.path)

def directed_reward(scores,task,a,b,criteria_ids,n_reps):
    vals=[]
    for cid in criteria_ids:
        for rep in range(n_reps):
            x=scores.get(cache_key(cid,task,a,b,rep));
            if x:vals.append((x.get("score_A",.5),x.get("score_B",.5)))
    if not vals:return .5,.5
    return sum(x[0] for x in vals)/len(vals),sum(x[1] for x in vals)/len(vals)

@dataclass
class PairScore:
    a:float;b:float;source_a:str;source_b:str

def score_pair(backend,problem,ta,tb,criterion,note,images,strict,stage):
    prompt=build_pair_prompt(problem,ta,tb,criterion,note,len(images));r=backend.score(prompt,images,stage)
    a,sa=score_evidence(r.text,r.tokens,r.positions,"<score_A>");b,sb=score_evidence(r.text,r.tokens,r.positions,"<score_B>")
    if strict and (a is None or b is None):raise ScoreEvidenceError("missing score evidence")
    return PairScore(.5 if a is None else a,.5 if b is None else b,sa,sb)

def score_directed_pairs(backend,tasks,needed_pairs,criteria,n_reps,cache,max_workers=4,on_error="raise",strict=True,ground_truth_note=""):
    cache.load();jobs=[];needed=0
    for task,pairs in needed_pairs.items():
        spec=tasks[task]
        for a,b in pairs:
            for crit in criteria:
                for rep in range(n_reps):
                    needed+=1; key=cache_key(crit["id"],task,a,b,rep)
                    if key in cache.data:cache.hits+=1;continue
                    swap=rep%2==1; ta=spec[a]["trace"];tb=spec[b]["trace"]
                    if swap:ta,tb=tb,ta
                    imgs=spec[a].get("images",[])+spec[b].get("images",[])
                    jobs.append((key,task,a,b,rep,crit,ta,tb,imgs,swap,(task,b,a) if swap else (task,a,b)))
    warm=[];rest=[];seen=set()
    for j in jobs:
        if j[-1] in seen:rest.append(j)
        else:seen.add(j[-1]);warm.append(j)
    results=dict(cache.data); errors=0; sources={"logprob":0,"text_fallback":0,"missing":0}
    def one(j):
        key,task,a,b,rep,crit,ta,tb,imgs,swap,_=j
        try:
            x=score_pair(backend,tasks[task][a]["problem"],ta,tb,crit,ground_truth_note,imgs,strict,f"pair-{task}-{a}-{b}-{rep}")
            aa,bb=(x.b,x.a) if swap else (x.a,x.b); sa,sb=(x.source_b,x.source_a) if swap else (x.source_a,x.source_b)
            return key,{"score_A":aa,"score_B":bb,"source_A":sa,"source_B":sb}
        except FullVerifierError:raise
        except Exception as e:raise CallError(str(e))
    def wave(items,workers):
        nonlocal errors
        if not items:return
        if workers<=1:
            for j in items:
                try:key,x=one(j);results[key]=x;cache.data[key]=x;cache.writes+=1
                except Exception:
                    if on_error=="raise":raise
                    errors+=1;results[j[0]]={"score_A":.5,"score_B":.5,"source_A":"missing","source_B":"missing"}
        else:
            with ThreadPoolExecutor(max_workers=min(workers,len(items))) as ex:
                futures=[ex.submit(one,j) for j in items]
                for j,f in zip(items,futures):
                    try:key,x=f.result();results[key]=x;cache.data[key]=x;cache.writes+=1
                    except Exception:
                        if on_error=="raise":raise
                        errors+=1;results[j[0]]={"score_A":.5,"score_B":.5,"source_A":"missing","source_B":"missing"}
    wave(warm,1);wave(rest,max_workers);cache.save()
    for x in results.values():
        for s in (x.get("source_A"),x.get("source_B")):
            if s in sources:sources[s]+=1
    return results,{"needed":needed,"jobs":len(jobs),"warm_prefixes":len(warm),"cache_hits":cache.hits,"cache_writes":cache.writes,"errors":errors,"source_counts":sources}

# ---------- public operations ----------
def _source_report(scores):
    counts={"logprob":0,"text_fallback":0,"missing":0}
    for x in scores:
        for s in (x.get("source_A"),x.get("source_B")):
            if s in counts:counts[s]+=1
    return counts

def run_compare(problem,trace_a,trace_b,criteria,*,images=None,ground_truth_note=None,n_evaluations=1,backend=None,strict=True,max_workers=4):
    note,crits=resolve_criteria(criteria,ground_truth_note);imgs=load_images(images,allow_url=bool(os.getenv("PI_VERIFIER_ALLOW_URL_IMAGES")))
    results=[]
    jobs=[(c,r) for c in crits for r in range(n_evaluations)]
    def one(j):
        c,r=j;return c["id"],r,score_pair(backend,problem,trace_a,trace_b,c,note,imgs,strict,f"compare-{c['id']}-{r}")
    if len(jobs)>1:
        with ThreadPoolExecutor(max_workers=min(max_workers,len(jobs))) as ex:results=list(ex.map(one,jobs))
    else:results=[one(jobs[0])]
    ra=sum(x[2].a for x in results)/len(results);rb=sum(x[2].b for x in results)/len(results)
    ev=[{"criterion_id":cid,"repeat":r,"score_A":x.a,"score_B":x.b,"source_A":x.source_a,"source_B":x.source_b} for cid,r,x in results]
    return {"status":"OK","mode":MODE,"rewards":{"candidate_A":ra,"candidate_B":rb},"evidence":ev,"logprob_sources":_source_report([{ "source_A":x.source_a,"source_B":x.source_b} for _,_,x in results]),"usage":backend.usage.snapshot()}

def run_select(problem,candidates,criteria,*,images=None,ground_truth_note=None,n_evaluations=1,pivots=2,seed=0,cache=None,backend=None,max_workers=4,on_error="raise",strict=True):
    note,crits=resolve_criteria(criteria,ground_truth_note);imgs=load_images(images,allow_url=bool(os.getenv("PI_VERIFIER_ALLOW_URL_IMAGES"))); n=len(candidates); names=[c["id"] for c in candidates]
    # candidate traces may include per-step images; preload and mark them
    specs=[]
    for c in candidates:
        trace,refs=normalize_trajectory(c.get("trajectory",c.get("steps"))); refs=c.get("_images",refs); cimgs=imgs+load_images(refs,allow_url=bool(os.getenv("PI_VERIFIER_ALLOW_URL_IMAGES"))); specs.append({"trace":trace,"images":cimgs,"problem":problem})
    tasks={"task":specs}; ring=ring_cycle(n,random.Random(seed)); cacheobj=cache or ScoreCache();
    scores,stats1=score_directed_pairs(backend,tasks,{"task":ring},crits,n_evaluations,cacheobj,max_workers,on_error,strict,note)
    def sf(a,b):return directed_reward(scores,"task",a,b,[c["id"] for c in crits],n_evaluations)
    w=[0.0]*n;c=[0]*n;accumulate(ring,sf,w,c);pv=select_pivots(w,c,pivots);pairs=pivot_round_pairs(n,pv)
    scores,stats2=score_directed_pairs(backend,tasks,{"task":pairs},crits,n_evaluations,cacheobj,max_workers,on_error,strict,note)
    w=[0.0]*n;c=[0]*n;accumulate(ring,sf,w,c);accumulate(pairs,sf,w,c);means=[w[i]/c[i] if c[i] else 0 for i in range(n)];order=sorted(range(n),key=lambda i:(-means[i],i));
    def ids(ps):return [[names[a],names[b]] for a,b in ps]
    source_counts=_source_report(list(scores.values()))
    return {"status":"SELECTED","mode":MODE,"winner":names[order[0]],"ranking":[names[i] for i in order],"scores":{names[i]:means[i] for i in range(n)},"tournament":{"ring_pairs":ids(ring),"selected_pivots":[names[i] for i in pv],"pivot_pairs":ids(pairs),"total_comparisons":len(ring)+len(pairs),"expected_comparisons":expected_pair_count(n,min(pivots,n)),"seed":seed,"pivots":pivots,"n_evaluations":n_evaluations,"criteria_ids":[c["id"] for c in crits]},"cache":{"path":cacheobj.path,"entries":len(cacheobj.data),"hits":cacheobj.hits,"writes":cacheobj.writes},"usage":backend.usage.snapshot(),"logprob_sources":source_counts,"logprob_parity":source_counts["logprob"]>0 and source_counts["text_fallback"]==0 and source_counts["missing"]==0}

def _progress_once(backend,problem,steps,checkpoint,images,strict):
    trace,refs=normalize_steps(steps);imgs=load_images(images+refs,allow_url=bool(os.getenv("PI_VERIFIER_ALLOW_URL_IMAGES")));p=build_progress_prompt(problem,trace,len(steps),[checkpoint],len(imgs));r=backend.score(p,imgs,f"progress-{checkpoint}");vals=extract_progress_scores(r.text,r.tokens,r.positions,1,strict=strict);return vals[0],"logprob" if r.tokens and r.positions else "text_fallback"
def _progress_source_counts(sources):
    counts={"logprob":0,"text_fallback":0,"missing":0}
    for source in sources:
        if source in counts: counts[source]+=1
    return counts

def run_track(problem,steps,*,images=None,checkpoint_steps=None,n_evaluations=1,backend=None,max_workers=4,strict=True):
    if checkpoint_steps is None: checkpoint_steps=list(range(2,len(steps))) if len(steps)>2 else list(range(1,len(steps)+1))
    if not checkpoint_steps or any(not isinstance(x,int) or x<1 or x>len(steps) for x in checkpoint_steps):raise ValueError("checkpoint_steps out of bounds")
    images=as_image_list(images or []); reps=[]; sources=[]
    for rep in range(n_evaluations):
        row=[]
        for k in checkpoint_steps:
            v,source=_progress_once(backend,problem,steps[:k],k,images,strict);row.append(v);sources.append(source)
        reps.append(row)
    scores=[sum(row[i] for row in reps)/len(reps) for i in range(len(checkpoint_steps))]
    return {"status":"OK","mode":MODE,"steps":checkpoint_steps,"scores":scores,"per_rep_scores":reps,"final":scores[-1],"logprob_sources":_progress_source_counts(sources),"usage":backend.usage.snapshot()}
class ProgressTracker:
    def __init__(self,problem,*,images=None,n_evaluations=1,backend=None,max_workers=4,strict=True,max_steps=MAX_STEPS):
        self.problem=problem;self.images=as_image_list(images or []);self.n_evaluations=n_evaluations;self.backend=backend;self.max_workers=max_workers;self.strict=strict;self.max_steps=max_steps;self._steps=[];self._scores=[];self._reps=[];self._sources=[]
    def update(self,step,images=None):
        if len(self._steps)>=self.max_steps:raise ValueError("tracker history bound exceeded")
        self._steps.append(step); self.images.extend(as_image_list(images or [])); k=len(self._steps);row=[]
        for _ in range(self.n_evaluations):
            v,source=_progress_once(self.backend,self.problem,self._steps,k,self.images,self.strict);row.append(v);self._sources.append(source)
        self._reps.append(row);score=sum(row)/len(row);self._scores.append(score);return score
    def result(self):
        if not self._steps:raise ValueError("no steps tracked")
        return {"status":"OK","mode":MODE,"steps":list(range(1,len(self._steps)+1)),"scores":list(self._scores),"per_rep_scores":[[self._reps[i][r] for i in range(len(self._steps))] for r in range(self.n_evaluations)],"final":self._scores[-1],"logprob_sources":_progress_source_counts(self._sources),"usage":self.backend.usage.snapshot()}

def online_progress(problem,steps,**kwargs):
    t=ProgressTracker(problem,**kwargs)
    for step in steps:t.update(step)
    return t.result()
