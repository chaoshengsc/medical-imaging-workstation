"""Execute an authorized frozen comparison for one selected native C3 cohort."""
import argparse,hashlib,json,os,subprocess,sys
from pathlib import Path
def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for label in ('cache','native_registration','old_package','new_package','release_json','output'):ap.add_argument(label,type=Path)
    ap.add_argument('--reuse-old-masks',type=Path)
    a=ap.parse_args();src=Path(__file__).resolve().parent
    sign=json.loads(a.release_json.read_text());assert sign['modality']=='fat' and sign['old_case_retest_complete']
    packs={'baseline':a.old_package,'candidate':a.new_package}
    for k,p in packs.items():
        for n,s in sign['packages'][k].items():assert hashlib.sha256((p/n).read_bytes()).hexdigest()==s
    assert sign['native_geometry_sha256']==hashlib.sha256((a.native_registration/'fat_native_geometry.json').read_bytes()).hexdigest()
    env=dict(os.environ,PYTHONPATH='.')
    def run(name,*args):
        subprocess.run([sys.executable,'-B',str(src/name),*map(str,args)],env=env,check=True)
    for k in ('baseline','candidate'):
        if k=='baseline' and a.reuse_old_masks:
            assert a.reuse_old_masks==Path(sign['prediction_dirs'][k])
        else:run('score_fat_pair.py','predict',a.cache,packs[k],a.release_json,k)
    tables=a.output
    run('score_fat_pair.py','compare',a.cache,a.release_json,tables/'fat_cold_paired.csv')
    run('fat_depth5mm.py',a.cache,a.release_json,tables/'fat_depth5mm_cold.csv')
    run('fat_hu_strata.py',a.cache,a.release_json,tables/'fat_hu_frozen.csv')
    run('summarize_fat_release.py',a.release_json,tables/'fat_cold_paired.csv',tables/'fat_native_cold_receipt.json')
if __name__=='__main__':main()
