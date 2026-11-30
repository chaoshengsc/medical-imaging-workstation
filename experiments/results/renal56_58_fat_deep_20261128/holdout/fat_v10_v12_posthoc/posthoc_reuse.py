"""Post hoc, version-locked supplementary comparison; the native v12 masks are reused."""
import sys,csv,json,hashlib,subprocess,os
from pathlib import Path
import numpy as np
reg=Path(__file__).resolve().parent.parent;cache=Path('experiments/.seg3d_cache/renal56_58_fat_deep_20261128/holdout');subdirs=['fat_v12_284/first_five','fat_v12_284/second_five','fat_support_294_313']
shaft=lambda f:hashlib.sha256(f.read_bytes()).hexdigest()
def run(script,*args):subprocess.run([sys.executable,'-B',str(reg/script),*map(str,args)],check=True,env=dict(os.environ,PYTHONPATH='.'))
for sid in subdirs:
 src=reg/sid;prior=json.loads((src/'fat_release.json').read_text())
 old=json.loads((reg/'fat_release.json').read_text())['packages']['baseline'];assert old['workstation_ui/object_masks.py']=='0eea6ac20037bf8d3328bda6529ab5fca8e6c4e7b57dfb66d3b99a4a4234075b'
 oc=cache/'baseline';assert all(shaft(oc/f)==h for f,h in old.items())
 cc=cache/'fat_v12_product_signed';assert all(shaft(cc/f)==h for f,h in prior['packages']['candidate'].items())
 assert prior['packages']['candidate']['workstation_ui/object_masks.py']=='04fc5c0afd6a9511eca409d3272b828bbf09bd4fe1dd61b32268526a845e3410'
 target=reg/'fat_v10_v12_posthoc'/sid.split('/')[-1];target.mkdir(parents=True,exist_ok=True);d=cache/sid
 signed=prior.copy();signed['packages']={'baseline':old,'candidate':prior['packages']['candidate']};signed['labels']={'baseline':'v10','candidate':'v12'};signed['prediction_dirs']={'baseline':str(d/'fat_posthoc_v10_native'),'candidate':prior['prediction_dirs']['candidate']};signed['posthoc_no_change_to_version_selection']=True
 cr=Path(signed['prediction_dirs']['candidate']);sb={f.name:shaft(f) for f in cr.glob('*.npz')};assert len(sb)==len(json.loads((d/'c3/selection.json').read_text())['accepted'])
 signed['v12_mask_digests_reused']=sb
 rel=target/'fat_release.json';rel.open('x').write(json.dumps(signed,indent=2))
 run('score_fat_pair.py','predict',d,oc,rel,'baseline');run('score_fat_pair.py','compare',d,rel,target/'fat_cold_paired.csv')
 run('fat_depth5mm.py',d,rel,target/'fat_depth5mm_cold.csv');run('fat_hu_strata.py',d,rel,target/'fat_hu_frozen.csv');run('summarize_fat_release.py',rel,target/'fat_cold_paired.csv',target/'fat_native_cold_receipt.json')
 assert sb=={f.name:shaft(f) for f in cr.glob('*.npz')}
run('fat_v12_284/summarize_groups.py',reg/'fat_v10_v12_posthoc')
