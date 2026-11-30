from pathlib import Path
import sys,json,hashlib,os,subprocess
import numpy as np
def sha(f):
 h=hashlib.sha256()
 with f.open('rb') as fp:
  for b in iter(lambda:fp.read(1<<20),b''):h.update(b)
 return h.hexdigest()
p,r=map(Path,sys.argv[1:]);g=json.loads((p/'kidney_preflight.json').read_text());cases=[x['case'] for x in g]
sources={x['case']:x['sha256'] for x in json.loads((p/'kits23/selection.json').read_text()) if x['file']=='imaging.nii.gz'}
prior=Path('experiments/.seg3d_cache/real_reference_20261127/verified_workstation_model/organs.onnx');weights={b:a for a,b in [v.split() for v in Path('models/CHECKSUMS.sha256').read_text().splitlines() if v and not v.startswith('#')]}
dest=p/'model_cache';dest.mkdir(exist_ok=True)
known=list(Path('experiments/.seg3d_cache').rglob('case_*.npz'));plan={};reuse={}
for case in cases:
 match=[f for f in known if f.name==f'{case}.npz' and 'model_cache' in f.parts]
 for f in match:
  with np.load(f,allow_pickle=False) as a:
   if str(a['source_sha256'])==sources[case] and str(a['graph_sha256'])==weights['models/organs.onnx'] and str(a['weights_sha256'])==weights['models/organs.onnx.data'] and not bool(a['used_fallback']):reuse[case]=f;break
 plan[case]='reuse_verified' if case in reuse else 'first_compute'
(r/'cpu_prior_plan.json').open('x').write(json.dumps(dict(plan=plan,previous_bound_npz_checked=len(known)),indent=2))
rows=[]
for x in g:
 c=x['case'];d=dest/(c+'.npz')
 if c in reuse:
  if d!=reuse[c]: os.link(reuse[c],d)
 else:subprocess.run([sys.executable,'-B','experiments/real_reference_validation/cache_renal_model.py',str(p/'kits23'/c/'imaging.nii.gz'),str(p/'kits23/selection.json'),str(prior),str(d)],check=True)
 with np.load(d,allow_pickle=False) as a:
  assert str(a['source_sha256'])==sources[c] and str(a['axes'])=='LPS' and str(a['case'])==c and not bool(a['used_fallback'])
  assert a['labels'].shape==tuple(x['shape']);np.testing.assert_array_equal(a['affine'],x['affine'])
  assert str(a['graph_sha256'])==weights['models/organs.onnx'] and str(a['weights_sha256'])==weights['models/organs.onnx.data']
  rows.append(dict(case=c,source_sha256=sources[c],npz_sha256=sha(d),source_shape_zyx=x['shape'],runtime_seconds=float(a['runtime_ms'])/1000,matched_affine=True,used_fallback=False,model_graph_sha256=str(a['graph_sha256']),model_weights_sha256=str(a['weights_sha256'])))
(r/'fixed_model_cache.json').open('x').write(json.dumps(rows,indent=2))
required=['preregistration.json','renal_label_selection.json','renal_eligibility.csv','renal_target_native_geometry.json','renal_source_identity.json','tumor_instance_src.json','tumor_instance_agreement.csv','cpu_prior_plan.json','fixed_model_cache.json'];(r/'before_release_manifest.json').open('x').write(json.dumps(dict(prepared=True,no_scores=True,definition='Independently preselected before candidate3 release; separate subgroup.',source_and_reference_sha256={k:sha(r/k) for k in required}),indent=2))
