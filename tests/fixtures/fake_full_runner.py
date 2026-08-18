#!/usr/bin/env python3
import json,sys
args=sys.argv[1:]; p=args[args.index('--input')+1]; data=json.load(open(p)); op=data.get('operation','select')
# The extension passes operation as a CLI flag, so inspect it too.
if '--operation' in args: op=args[args.index('--operation')+1]
if op=='compare': out={'status':'OK','mode':'llm-verifier','rewards':{'candidate_A':.8,'candidate_B':.2}}
elif op in ('track','progress'): out={'status':'OK','mode':'llm-verifier','steps':[1],'scores':[.5],'per_rep_scores':[[.5]],'final':.5}
else: out={'status':'SELECTED','mode':'llm-verifier','winner':'a','ranking':['a','b']}
print(json.dumps(out))
