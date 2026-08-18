"""Deterministic coverage for the true-logprob core (no network calls)."""
from __future__ import annotations
import json
from pathlib import Path
import pytest
from conftest import load_runner_module
m=load_runner_module(); f=m.full
RUNNER=Path(__file__).resolve().parents[1]/"bin"/"pi-llm-verifier.py"

def test_score_expectation_and_token_variants():
    toks=["analysis","<score_A>",">A","</score_A>"]
    lps=[[],[],[(">A",-0.1),(" B",-1.0)],[]]
    score,source=f.score_evidence("<score_A>A</score_A>",toks,lps,"<score_A>")
    assert source=="logprob" and .8 < score <= 1
    score,source=f.score_evidence("<score_B> t </score_B>",None,None,"<score_B>")
    assert source=="text_fallback" and score==0

def test_missing_score_strict():
    with pytest.raises(f.ScoreEvidenceError): f.extract_score("no score",None,None,"<score_A>",strict=True)

def test_progress_scale_is_inverted():
    assert f.extract_progress_scores("<c1>A</c1>\n<c2>T</c2>",None,None,2)==[0.0,1.0]

def test_criteria_loader_comments_and_stable_ids(tmp_path):
    p=tmp_path/"c.md";p.write_text("<!-- hidden -->\n## Ground Truth Note\nTrust output.\n## Criteria\n### One {#one}\nInstruction one.\n### One\nInstruction two.")
    note,cs=f.load_criteria_file(str(p)); assert note=="Trust output."; assert [x["id"] for x in cs]==["one","one_2"]

def test_ppt_formula_and_ring():
    ring=f.ring_cycle(5,__import__('random').Random(4)); assert len(ring)==5 and sorted(a for a,b in ring)==list(range(5)) and sorted(b for a,b in ring)==list(range(5))
    assert f.expected_pair_count(7,2)==7+2*5+1
    assert f.pivot_round_pairs(4,[0,2])==[(1,0),(1,2),(3,0),(3,2),(0,2)]

def test_images_magic_and_url_opt_in(tmp_path):
    p=tmp_path/"x.png";p.write_bytes(b"\x89PNG\r\n\x1a\nabc")
    assert f.load_image(str(p))["mime"]=="image/png"
    with pytest.raises(f.ImageError): f.load_image("https://example.invalid/x.png")
    with pytest.raises(f.ImageError): f.load_image(b"not-an-image")

def test_structured_evidence_separates_observations():
    text,imgs=f.normalize_steps([{"step":1,"action":"run tests","command":"pytest -q","stdout":"8 passed","stderr":"","files_changed":["x.py"],"images":[]}])
    assert "Action (agent narration)" in text and "Observed output (stdout)" in text and "8 passed" in text and imgs==[]

def test_http_request_shape_and_logprobs(monkeypatch):
    seen={}
    class Resp:
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def read(self,n):
            seen['limit']=n
            return json.dumps({'choices':[{'message':{'content':'<score_A>A</score_A>'},'logprobs':None}]}).encode()
    def fake_open(req,timeout):
        seen['url']=req.full_url; seen['body']=json.loads(req.data); seen['auth']=req.get_header('Authorization'); seen['timeout']=timeout; return Resp()
    monkeypatch.setattr(f,'urlopen',fake_open)
    cfg=f.HttpConfig('http://example.test/v1','secret','model',7,{'X-Test':'ok'})
    r=f.chat_completion(cfg,'prompt')
    assert seen['url'].endswith('/chat/completions') and seen['body']['logprobs'] is True and seen['body']['top_logprobs']==20
    assert seen['auth']=='Bearer secret' and seen['timeout']==7 and r.text.startswith('<score_A>')

def test_http_config_requires_endpoint(monkeypatch):
    monkeypatch.delenv("PI_VERIFIER_LLM_ENDPOINT",raising=False);monkeypatch.delenv("OPENAI_BASE_URL",raising=False)
    with pytest.raises(f.FullVerifierError) as e:f.http_config()
    assert e.value.block_reason=="llm_verifier_not_configured"

def test_full_cli_missing_endpoint_is_blocked(tmp_path):
    p=tmp_path/"in.json";p.write_text(json.dumps({"task":"t","criteria":["c"],"candidates":[{"id":"a","trajectory":"a"},{"id":"b","trajectory":"b"}]}))
    import subprocess,sys
    r=subprocess.run([sys.executable,str(RUNNER),"--mode","llm-verifier","--input",str(p)],capture_output=True,text=True)
    report=json.loads(r.stdout);assert r.returncode==3 and report["status"]=="BLOCKED"

def test_structured_track_reaches_backend_configuration_gate(tmp_path):
    p=tmp_path/"track.json";p.write_text(json.dumps({"operation":"track","task":"t","criteria":["c"],"steps":[{"step":1,"action":"run tests","stdout":"1 passed"}]}))
    import subprocess,sys
    r=subprocess.run([sys.executable,str(RUNNER),"--mode","llm-verifier","--operation","track","--input",str(p)],capture_output=True,text=True)
    report=json.loads(r.stdout)
    assert r.returncode==3 and report["status"]=="BLOCKED"
    assert report["block_reason"]=="llm_verifier_not_configured"
