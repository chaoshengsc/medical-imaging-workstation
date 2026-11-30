"""Launch an explicitly released frozen stage, reusing baseline images/masks where available."""
from argparse import ArgumentParser
from pathlib import Path
import hashlib,json,os,shutil,subprocess,sys

def sha256(p):
    h=hashlib.sha256()
    with p.open('rb') as f:
        for block in iter(lambda:f.read(1<<20),b''):h.update(block)
    return h.hexdigest()
def main():
    a=ArgumentParser(description=__doc__)
    for key in ('cache','source_results','baseline_package','candidate_package','manifest','output'):a.add_argument(key,type=Path)
    a.add_argument('manifest_sha256');a.add_argument('--newly-unblinded',action='store_true')
    q=a.parse_args();scripts=Path(__file__).resolve().parent
    assert sha256(q.manifest)==q.manifest_sha256
    signed=json.loads(q.manifest.read_text())
    candidate=signed["files"]
    assert all(sha256(q.candidate_package/k)==s for k,s in candidate.items())
    b=json.loads((scripts/'preregistration.json').read_text())['baseline_signed_files']
    assert all(sha256(q.baseline_package/k)==s for k,s in b.items())
    out=q.output;out.mkdir(exist_ok=False)
    shutil.copyfile(q.source_results/'renal_label_selection.json',out/'renal_label_selection.json')
    f=out/'renal_release.json'
    with f.open('x') as h:json.dump(dict(modality='renal',old_case_retest_complete=True,stage=(('independent supplementary right bulky mass cohort, screened from 00085' if 'renal_right_mass_85_124' in str(q.source_results) else 'independent four upper-pole tumor subjects, screened from 00070') if q.newly_unblinded else 'disclosed patient retest'),manifest_sha256=q.manifest_sha256,packages=dict(baseline=b,candidate=candidate)),h,indent=2)
    jobs=[]
    if q.newly_unblinded:
        assert not (q.cache/'renal_mask_scratch').exists()
        assert (q.source_results/'before_release_manifest.json').is_file()
        jobs.append(('baseline',q.baseline_package))
    else:
        base=q.source_results/'renal_first_four_disclosed_retest'/'baseline_reuse.json'
        expected=json.loads(base.read_text())
        for fn,sig in expected['baseline_hashes'].items():
            old=q.source_results/fn
            assert sha256(old)==sig
            if fn!='renal_label_selection.json':shutil.copyfile(old,out/fn)
        for fn,sig in expected['packed_old_mask_hashes'].items():assert sha256(q.cache/'renal_mask_scratch'/fn)==sig
    jobs.append(('candidate',q.candidate_package))
    env=dict(os.environ,PYTHONPATH='.')
    def launch(s,*args):
        subprocess.run([sys.executable,'-B',str(scripts/s),*map(str,args)],env=env,check=True)
    for name,pkg in jobs:launch('score_renal_repairs.py',q.cache,pkg,f,out,name)
    launch('summarize_target_renal.py',out)
    launch('summarize_retested_patients.py',out)
    launch('check_midpoint_sidecars.py',q.cache,out)
    print('complete',out,flush=True)
if __name__=='__main__':main()
